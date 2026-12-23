"""저장된 G2B 원본 JSON을 현재 모델과 매퍼로 다시 적재한다.

외부 API는 호출하지 않는다. notices -> contracts -> results 순서로 복구하고,
각 종류 안에서는 파일명 날짜 순서로 처리해 나중에 수집한 값이 마지막에 남는다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from g2b.models import BidAnnouncement, BidContract, BidResult
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_CONTRACT_NO,
    bulk_upsert,
    classify_license_limit_scope,
    industry_text_matches_service,
    is_eligible_notice_for_service,
    license_limit_text_for_notice,
    map_contract_item_to_bid_contract,
    map_notice_to_announcement,
    map_notice_to_contract,
    map_successful_bid_to_result,
    ntce_key,
)


DEFAULT_RAW_ROOT = (
    Path(__file__).resolve().parents[3]
    / 'data'
    / 'collected'
    / 'api_raw'
)
VALID_TYPES = ('notices', 'contracts', 'results')
DATE_PATTERN = re.compile(r'(?<!\d)(\d{8})(?!\d)')
TYPE_SEPARATOR = re.compile(r'[,/]')
NOTICE_CONTEXT_FIELDS = (
    'ntce_date',
    'presume_price',
    'procurement_method',
    'bid_method',
    'win_method',
    'std_contract_method',
    'license_limit_list',
)
ANNOUNCEMENT_UNIQUE_FIELDS = ('bid_ntce_no', 'bid_ntce_ord')
CONTRACT_UNIQUE_FIELDS = (
    'bid_ntce_no',
    'bid_ntce_ord',
    'contract_no',
    'contract_ord',
)
RESULT_UNIQUE_FIELDS = (
    'bid_ntce_no',
    'bid_ntce_ord',
    'company_bizno',
    'bid_class_no',
    'bid_progress_ord',
)


@dataclass
class ReplayStats:
    files: int = 0
    source_items: int = 0
    invalid_items: int = 0
    skipped_items: int = 0
    mapped_rows: int = 0
    missing_context: int = 0
    created: int = 0
    updated: int = 0
    secondary_created: int = 0
    secondary_updated: int = 0
    legacy_promoted: int = 0
    legacy_removed: int = 0
    unique_keys: set[tuple] = field(default_factory=set)


def raw_file_sort_key(path: Path) -> tuple[str, str, str, str]:
    if (
        path.name.startswith('checkpoint_')
        and path.parent.name in {
            'enrichment_checkpoints',
            'notice_backfill_checkpoints',
        }
    ):
        # 공고번호 속 8자리 숫자를 날짜로 오인하지 않는다. 일반 날짜
        # 원본을 합친 뒤 checkpoint의 공식 근거를 마지막에 적용한다.
        return '99999999', '99999999', path.name, str(path)
    dates = DATE_PATTERN.findall(path.name)
    start = dates[0] if dates else '99999999'
    end = dates[1] if len(dates) > 1 else start
    return start, end, path.name, str(path)


def discover_raw_files(raw_root: Path) -> dict[str, list[Path]]:
    discovered = {
        'notices': [],
        'contracts': [],
        'results': [],
        'enrichment': [],
    }
    if not raw_root.exists() or not raw_root.is_dir():
        raise CommandError(f'원본 디렉터리를 찾을 수 없어요: {raw_root}')

    for path in raw_root.rglob('*.json'):
        name = path.name
        if name.startswith('notices_enrichment_'):
            discovered['enrichment'].append(path)
        elif (
            name.startswith('checkpoint_')
            and path.parent.name in {
                'enrichment_checkpoints',
                'notice_backfill_checkpoints',
            }
        ):
            discovered['enrichment'].append(path)
        elif name.startswith('winning_bids_'):
            discovered['results'].append(path)
        elif name.startswith('contracts_'):
            discovered['contracts'].append(path)
        elif name.startswith('notices_'):
            discovered['notices'].append(path)

    for paths in discovered.values():
        paths.sort(key=raw_file_sort_key)
    return discovered


def load_raw_items(path: Path) -> tuple[list[dict[str, Any]], int]:
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CommandError(f'JSON을 읽을 수 없어요: {path} ({exc})') from exc

    raw_items: Any = payload
    if isinstance(payload, dict):
        raw_items = payload.get('items')
        if (
            path.name.startswith('checkpoint_')
            and path.parent.name in {
                'enrichment_checkpoints',
                'notice_backfill_checkpoints',
            }
            and str(payload.get('licenseLookupStatus') or '') in {
                'pending_persist',
                'matched',
                'rejected',
            }
        ):
            notice_items = payload.get('noticeItems')
            license_items = payload.get('licenseLimitItems')
            if (
                isinstance(notice_items, list)
                and isinstance(license_items, list)
            ):
                bid_ntce_no = str(payload.get('bidNtceNo') or '')
                bid_ntce_ord = str(payload.get('bidNtceOrd') or '')
                industry_keyword = str(
                    settings.G2B_SERVER_FILTERS['notice'].get(
                        'indstrytyNm'
                    )
                    or ''
                ).strip()
                license_scope = classify_license_limit_scope(
                    license_items,
                    bid_ntce_no,
                    bid_ntce_ord,
                    industry_keyword,
                )
                license_text = license_limit_text_for_notice(
                    license_items,
                    bid_ntce_no,
                    bid_ntce_ord,
                )
                if license_scope in {'matched', 'rejected'} and license_text:
                    raw_items = [
                        {
                            **item,
                            'mainCnsttyNm': license_text,
                            '_officialLicenseScope': license_scope,
                            '_officialLicenseCheckedAt': str(
                                payload.get('licenseCheckedAt')
                                or payload.get('checkedAt')
                                or ''
                            ),
                        }
                        for item in notice_items
                        if isinstance(item, dict)
                        and ntce_key(item) == (bid_ntce_no, bid_ntce_ord)
                    ]
        if raw_items is None:
            try:
                raw_items = payload['response']['body']['items']
            except (KeyError, TypeError):
                raw_items = None
        if isinstance(raw_items, dict):
            nested_items = raw_items.get('item', [])
            raw_items = [nested_items] if isinstance(nested_items, dict) else nested_items

    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        raise CommandError(f'JSON 최상위 items가 배열이 아니에요: {path}')

    items = [item for item in raw_items if isinstance(item, dict)]
    return items, len(raw_items) - len(items)


def iter_batches(
    items: list[dict[str, Any]],
    batch_size: int,
) -> Iterable[list[dict[str, Any]]]:
    for start in range(0, len(items), batch_size):
        yield items[start:start + batch_size]


def merge_nonempty(target: dict[str, Any], source: dict[str, Any]) -> None:
    for key, value in source.items():
        if value not in (None, ''):
            target[key] = value


def sparse_upsert_row(
    row: dict[str, Any],
    unique_fields: tuple[str, ...],
) -> dict[str, Any]:
    """빈 매핑값이 기존 정상값을 지우지 않게 갱신 행을 성기게 만든다."""
    return {
        key: value
        for key, value in row.items()
        if key in unique_fields or value not in (None, '')
    }


def normalized_types(values: list[str] | None) -> tuple[str, ...]:
    if not values:
        return VALID_TYPES

    selected: list[str] = []
    for value in values:
        selected.extend(
            part.strip()
            for part in TYPE_SEPARATOR.split(value)
            if part.strip()
        )
    invalid = sorted(set(selected) - set(VALID_TYPES))
    if invalid:
        raise CommandError(
            f"--types는 {', '.join(VALID_TYPES)}만 쓸 수 있어요: {', '.join(invalid)}"
        )
    if not selected:
        raise CommandError('--types에 하나 이상 지정해 주세요.')
    return tuple(data_type for data_type in VALID_TYPES if data_type in selected)


class Command(BaseCommand):
    help = '저장된 api_raw JSON을 외부 API 호출 없이 현재 매퍼로 다시 적재합니다.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='JSON 파싱과 매핑만 하고 DB에는 쓰지 않음',
        )
        parser.add_argument(
            '--raw-root',
            default=str(DEFAULT_RAW_ROOT),
            help='api_raw 루트 디렉터리',
        )
        parser.add_argument(
            '--types',
            nargs='+',
            help='복구 종류: notices contracts results (쉼표 구분도 가능)',
        )
        parser.add_argument(
            '--batch-size',
            type=int,
            default=1000,
            help='한 번에 upsert할 행 수 (기본 1000)',
        )

    def handle(self, *args, **options):
        raw_root = Path(options['raw_root']).expanduser().resolve()
        selected_types = normalized_types(options.get('types'))
        batch_size = options['batch_size']
        dry_run = options['dry_run']
        if batch_size <= 0:
            raise CommandError('--batch-size는 1 이상이어야 해요.')

        files = discover_raw_files(raw_root)
        selected_files = [
            path
            for data_type in selected_types
            for path in files[data_type]
        ]
        context_files = list(files['notices'])
        if {'notices', 'contracts', 'results'} & set(selected_types):
            context_files.extend(files['enrichment'])

        # 쓰기 전에 선택된 파일을 전부 한 번 검증한다. 중간 파일이 깨져 있어
        # 앞쪽 파일만 적재되는 반쪽 복구를 피하려는 사전 점검이다.
        preflight_files = sorted(
            set(selected_files + context_files),
            key=raw_file_sort_key,
        )
        for path in preflight_files:
            load_raw_items(path)

        self.stdout.write(f'원본 복구: {raw_root}')
        self.stdout.write(
            f"  종류: {', '.join(selected_types)} / batch {batch_size:,}"
            + (' / dry-run' if dry_run else '')
        )
        if not selected_files:
            self.stdout.write(self.style.WARNING('  선택한 종류의 원본 파일이 없어요.'))

        regular_notice_index, notice_context_index, context_summary = (
            self._build_notice_indexes(files, selected_types)
        )
        stats: dict[str, ReplayStats] = {}
        recovered_notice_keys: set[tuple[str, str]] = set()

        if 'notices' in selected_types:
            notice_paths = sorted(
                [*files['notices'], *files['enrichment']],
                key=raw_file_sort_key,
            )
            stats['notices'] = self._replay_notices(
                notice_paths,
                notice_context_index,
                batch_size=batch_size,
                dry_run=dry_run,
            )
            recovered_notice_keys = set(stats['notices'].unique_keys)
        if 'contracts' in selected_types:
            stats['contracts'] = self._replay_contracts(
                files['contracts'],
                notice_context_index,
                recovered_notice_keys,
                batch_size=batch_size,
                dry_run=dry_run,
            )
        if 'results' in selected_types:
            stats['results'] = self._replay_results(
                files['results'],
                notice_context_index,
                batch_size=batch_size,
                dry_run=dry_run,
            )

        self._write_summary(stats, context_summary, dry_run=dry_run)

    def _build_notice_indexes(
        self,
        files: dict[str, list[Path]],
        selected_types: tuple[str, ...],
    ) -> tuple[
        dict[tuple[str, str], dict[str, Any]],
        dict[tuple[str, str], dict[str, Any]],
        dict[str, int],
    ]:
        regular_index: dict[tuple[str, str], dict[str, Any]] = {}
        context_index: dict[tuple[str, str], dict[str, Any]] = {}
        authoritative_index: dict[
            tuple[str, str], tuple[str, str, dict[str, Any]]
        ] = {}
        summary = {'files': 0, 'items': 0, 'invalid': 0, 'keys': 0}

        sources: list[tuple[Path, bool]] = [
            (path, True) for path in files['notices']
        ]
        if {'notices', 'contracts', 'results'} & set(selected_types):
            sources.extend((path, False) for path in files['enrichment'])
        sources.sort(key=lambda source: raw_file_sort_key(source[0]))

        for path, is_regular_notice in sources:
            items, invalid_count = load_raw_items(path)
            summary['files'] += 1
            summary['items'] += len(items) + invalid_count
            summary['invalid'] += invalid_count
            for item in items:
                key = ntce_key(item)
                if not key[0]:
                    summary['invalid'] += 1
                    continue
                merge_nonempty(context_index.setdefault(key, {}), item)
                if item.get('_officialLicenseScope') in {
                    'matched',
                    'rejected',
                }:
                    authority_key = (
                        str(item.get('_officialLicenseCheckedAt') or ''),
                        str(path),
                    )
                    existing_authority = authoritative_index.get(key)
                    if (
                        existing_authority is None
                        or authority_key > existing_authority[:2]
                    ):
                        authoritative_index[key] = (
                            *authority_key,
                            item,
                        )
                if is_regular_notice:
                    merge_nonempty(regular_index.setdefault(key, {}), item)

        # 일반 notice가 뒤에서 합쳐져도 전용 면허 API의 최신 근거가
        # 최종값이 되게 별도로 한 번 더 덮는다.
        for key, (_checked_at, _path, item) in authoritative_index.items():
            merge_nonempty(context_index.setdefault(key, {}), item)

        summary['keys'] = len(context_index)
        return regular_index, context_index, summary

    def _replay_notices(
        self,
        paths: list[Path],
        notice_index: dict[tuple[str, str], dict[str, Any]],
        *,
        batch_size: int,
        dry_run: bool,
    ) -> ReplayStats:
        stats = ReplayStats()
        for path in paths:
            items, invalid_count = load_raw_items(path)
            stats.files += 1
            stats.source_items += len(items) + invalid_count
            stats.invalid_items += invalid_count
            for source_batch in iter_batches(items, batch_size):
                announcement_rows = []
                notice_contract_rows = []
                authoritative_license_rows: dict[
                    tuple[str, str], str
                ] = {}
                for source_item in source_batch:
                    key = ntce_key(source_item)
                    if not key[0]:
                        stats.skipped_items += 1
                        continue
                    item = notice_index.get(key, source_item)
                    # 과거 파일을 현재 시각의 upcoming 조건으로 다시 거르면
                    # 전부 탈락한다. 수집 당시와 동일한 적격/가격 조건만 적용한다.
                    if not is_eligible_notice_for_service(item):
                        stats.skipped_items += 1
                        continue
                    announcement_row = map_notice_to_announcement(item)
                    industry_keyword = str(
                        settings.G2B_SERVER_FILTERS['notice'].get(
                            'indstrytyNm'
                        )
                        or ''
                    ).strip()
                    license_text = str(
                        announcement_row.get('license_limit_list') or ''
                    ).strip()
                    official_scope = str(
                        item.get('_officialLicenseScope') or ''
                    )
                    if (
                        industry_keyword
                        and license_text
                        and not industry_text_matches_service(
                            license_text,
                            industry_keyword,
                        )
                        and official_scope != 'rejected'
                    ):
                        stats.skipped_items += 1
                        continue
                    if industry_keyword:
                        announcement_row['service_scope_confirmed'] = (
                            official_scope != 'rejected'
                        )
                    if (
                        official_scope in {'matched', 'rejected'}
                        and license_text
                    ):
                        authoritative_license_rows[key] = license_text
                    announcement_rows.append(
                        sparse_upsert_row(
                            announcement_row,
                            ANNOUNCEMENT_UNIQUE_FIELDS,
                        )
                    )
                    notice_contract_rows.append(
                        sparse_upsert_row(
                            map_notice_to_contract(item),
                            CONTRACT_UNIQUE_FIELDS,
                        )
                    )
                    stats.mapped_rows += 1
                    stats.unique_keys.add(key)

                if dry_run or not announcement_rows:
                    continue
                with transaction.atomic():
                    created, updated = bulk_upsert(
                        BidAnnouncement,
                        announcement_rows,
                        unique_fields=list(ANNOUNCEMENT_UNIQUE_FIELDS),
                    )
                    secondary_created, secondary_updated = bulk_upsert(
                        BidContract,
                        notice_contract_rows,
                        unique_fields=list(CONTRACT_UNIQUE_FIELDS),
                    )
                    for key, license_text in authoritative_license_rows.items():
                        BidContract.objects.filter(
                            bid_ntce_no=key[0],
                            bid_ntce_ord=key[1],
                        ).update(license_limit_list=license_text)
                stats.created += created
                stats.updated += updated
                stats.secondary_created += secondary_created
                stats.secondary_updated += secondary_updated
        return stats

    def _replay_contracts(
        self,
        paths: list[Path],
        raw_notice_index: dict[tuple[str, str], dict[str, Any]],
        recovered_notice_keys: set[tuple[str, str]],
        *,
        batch_size: int,
        dry_run: bool,
    ) -> ReplayStats:
        stats = ReplayStats()
        latest_contract_orders = self._latest_contract_orders(
            paths,
            recovered_notice_keys,
            batch_size=batch_size,
        )
        self._reconcile_legacy_contracts(
            latest_contract_orders,
            stats,
            batch_size=batch_size,
            dry_run=dry_run,
        )

        for path in paths:
            items, invalid_count = load_raw_items(path)
            stats.files += 1
            stats.source_items += len(items) + invalid_count
            stats.invalid_items += invalid_count
            construction_items = [
                item
                for item in items
                if str(item.get('bsnsDivNm', '') or '').strip() == '공사'
            ]
            stats.skipped_items += len(items) - len(construction_items)

            for source_batch in iter_batches(construction_items, batch_size):
                source_keys = {
                    ntce_key(item) for item in source_batch if ntce_key(item)[0]
                }
                allowed_keys = self._existing_announcement_keys(source_batch)
                allowed_keys.update(source_keys & recovered_notice_keys)
                allowed_batch = [
                    item for item in source_batch if ntce_key(item) in allowed_keys
                ]
                stats.skipped_items += len(source_batch) - len(allowed_batch)
                contexts = self._contract_contexts(
                    allowed_batch,
                    raw_notice_index,
                )
                rows = []
                for item in allowed_batch:
                    key = ntce_key(item)
                    if not key[0]:
                        stats.skipped_items += 1
                        continue
                    context = contexts.get(key)
                    if not context:
                        stats.missing_context += 1
                    row = sparse_upsert_row(
                        map_contract_item_to_bid_contract(item, context),
                        CONTRACT_UNIQUE_FIELDS,
                    )
                    rows.append(row)
                    stats.mapped_rows += 1
                    stats.unique_keys.add(
                        (
                            row['bid_ntce_no'],
                            row['bid_ntce_ord'],
                            row['contract_no'],
                            row['contract_ord'],
                        )
                    )

                if dry_run or not rows:
                    continue
                with transaction.atomic():
                    created, updated = bulk_upsert(
                        BidContract,
                        rows,
                        unique_fields=list(CONTRACT_UNIQUE_FIELDS),
                    )
                stats.created += created
                stats.updated += updated
        return stats

    def _latest_contract_orders(
        self,
        paths: list[Path],
        recovered_notice_keys: set[tuple[str, str]],
        *,
        batch_size: int,
    ) -> dict[tuple[str, str, str], str]:
        """시간순 raw에서 각 예전 3열 키의 마지막 실제 계약차수를 찾는다."""
        latest_orders: dict[tuple[str, str, str], str] = {}
        for path in paths:
            items, _invalid_count = load_raw_items(path)
            construction_items = [
                item
                for item in items
                if str(item.get('bsnsDivNm', '') or '').strip() == '공사'
            ]
            for source_batch in iter_batches(construction_items, batch_size):
                source_keys = {
                    ntce_key(item) for item in source_batch if ntce_key(item)[0]
                }
                allowed_keys = self._existing_announcement_keys(source_batch)
                allowed_keys.update(source_keys & recovered_notice_keys)
                for item in source_batch:
                    if ntce_key(item) not in allowed_keys:
                        continue
                    mapped = map_contract_item_to_bid_contract(item)
                    contract_no = mapped['contract_no']
                    contract_ord = mapped['contract_ord']
                    if not contract_no or not contract_ord:
                        continue
                    legacy_key = (
                        mapped['bid_ntce_no'],
                        mapped['bid_ntce_ord'],
                        contract_no,
                    )
                    latest_orders[legacy_key] = contract_ord
        return latest_orders

    def _reconcile_legacy_contracts(
        self,
        latest_orders: dict[tuple[str, str, str], str],
        stats: ReplayStats,
        *,
        batch_size: int,
        dry_run: bool,
    ) -> None:
        """차수 없는 기존 snapshot을 마지막 차수로 승격하거나 중복 제거한다."""
        targets = list(latest_orders.items())
        for start in range(0, len(targets), batch_size):
            target_batch = dict(targets[start:start + batch_size])
            bid_numbers = sorted({key[0] for key in target_batch})
            contract_numbers = sorted({key[2] for key in target_batch})
            target_orders = sorted(set(target_batch.values()))
            queryset = BidContract.objects.filter(
                bid_ntce_no__in=bid_numbers,
                contract_no__in=contract_numbers,
                contract_ord__in=['', *target_orders],
            ).only(
                'id',
                'bid_ntce_no',
                'bid_ntce_ord',
                'contract_no',
                'contract_ord',
            )

            if dry_run:
                self._apply_legacy_reconciliation_plan(
                    list(queryset),
                    target_batch,
                    stats,
                    write=False,
                )
                continue

            # repair는 scheduler를 멈추고 실행하는 게 원칙이지만, 같은 행을
            # 건드리는 동시 실행에도 빈차수/목표차수 판단이 흔들리지 않게 잠근다.
            with transaction.atomic():
                self._apply_legacy_reconciliation_plan(
                    list(queryset.select_for_update()),
                    target_batch,
                    stats,
                    write=True,
                )

    def _apply_legacy_reconciliation_plan(
        self,
        rows: list[BidContract],
        target_batch: dict[tuple[str, str, str], str],
        stats: ReplayStats,
        *,
        write: bool,
    ) -> None:
        row_index = {
            (
                row.bid_ntce_no,
                row.bid_ntce_ord,
                row.contract_no,
                row.contract_ord,
            ): row
            for row in rows
        }
        promote_rows: list[BidContract] = []
        remove_ids: list[int] = []

        for legacy_key, target_ord in target_batch.items():
            legacy_row = row_index.get((*legacy_key, ''))
            if legacy_row is None:
                continue
            target_row = row_index.get((*legacy_key, target_ord))
            if target_row is not None:
                # 중간 실패로 목표차수와 legacy가 함께 남은 경우 raw 목표행을
                # 정본으로 두고, 더 이상 식별할 수 없는 빈차수 중복만 정리한다.
                stats.legacy_removed += 1
                remove_ids.append(legacy_row.pk)
            else:
                stats.legacy_promoted += 1
                legacy_row.contract_ord = target_ord
                promote_rows.append(legacy_row)

        if not write:
            return
        if remove_ids:
            BidContract.objects.filter(pk__in=remove_ids).delete()
        if promote_rows:
            BidContract.objects.bulk_update(
                promote_rows,
                ['contract_ord'],
                batch_size=len(promote_rows),
            )

    def _existing_announcement_keys(
        self,
        items: list[dict[str, Any]],
    ) -> set[tuple[str, str]]:
        keys = {ntce_key(item) for item in items if ntce_key(item)[0]}
        bid_numbers = sorted({key[0] for key in keys})
        return set(
            BidAnnouncement.objects.filter(
                bid_ntce_no__in=bid_numbers,
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        ) & keys

    def _contract_contexts(
        self,
        items: list[dict[str, Any]],
        raw_notice_index: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        keys = {ntce_key(item) for item in items if ntce_key(item)[0]}
        bid_numbers = sorted({key[0] for key in keys})
        contexts: dict[tuple[str, str], dict[str, Any]] = {}

        announcement_rows = list(BidAnnouncement.objects.filter(
            bid_ntce_no__in=bid_numbers,
        ).values(
            'bid_ntce_no',
            'bid_ntce_ord',
            'presume_price',
            'license_limit_list',
        ))
        for row in announcement_rows:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            if key in keys:
                merge_nonempty(contexts.setdefault(key, {}), row)

        placeholder_rows = BidContract.objects.filter(
            bid_ntce_no__in=bid_numbers,
            contract_no=PLACEHOLDER_CONTRACT_NO,
        ).values(
            'bid_ntce_no',
            'bid_ntce_ord',
            *NOTICE_CONTEXT_FIELDS,
        )
        for row in placeholder_rows:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            if key in keys:
                merge_nonempty(contexts.setdefault(key, {}), row)

        # DB Announcement의 전용 면허 근거는 예전 NOTICE 문구보다 우선한다.
        for row in announcement_rows:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            if key in keys:
                merge_nonempty(contexts.setdefault(key, {}), row)

        # 저장된 DB 문맥보다 raw notice의 공식 필드를 우선한다.
        for key in keys:
            raw_notice = raw_notice_index.get(key)
            if raw_notice:
                merge_nonempty(
                    contexts.setdefault(key, {}),
                    map_notice_to_contract(raw_notice),
                )
        # raw가 예전 일반 공고 문구라면 현재 DB의 전용 면허 근거를
        # 되돌리면 안 된다.
        for row in announcement_rows:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            if key in keys:
                merge_nonempty(contexts.setdefault(key, {}), row)
        return contexts

    def _replay_results(
        self,
        paths: list[Path],
        raw_notice_index: dict[tuple[str, str], dict[str, Any]],
        *,
        batch_size: int,
        dry_run: bool,
    ) -> ReplayStats:
        stats = ReplayStats()
        for path in paths:
            items, invalid_count = load_raw_items(path)
            stats.files += 1
            stats.source_items += len(items) + invalid_count
            stats.invalid_items += invalid_count
            for source_batch in iter_batches(items, batch_size):
                contexts = self._result_contexts(source_batch, raw_notice_index)
                rows = []
                for item in source_batch:
                    key = ntce_key(item)
                    if not key[0]:
                        stats.skipped_items += 1
                        continue
                    context = contexts.get(key)
                    if not context:
                        stats.missing_context += 1
                    row = sparse_upsert_row(
                        map_successful_bid_to_result(item, context),
                        RESULT_UNIQUE_FIELDS,
                    )
                    rows.append(row)
                    stats.mapped_rows += 1
                    stats.unique_keys.add(
                        (
                            row['bid_ntce_no'],
                            row['bid_ntce_ord'],
                            row['company_bizno'],
                            row['bid_class_no'],
                            row['bid_progress_ord'],
                        )
                    )

                if dry_run or not rows:
                    continue
                with transaction.atomic():
                    created, updated = bulk_upsert(
                        BidResult,
                        rows,
                        unique_fields=list(RESULT_UNIQUE_FIELDS),
                    )
                stats.created += created
                stats.updated += updated
        return stats

    def _result_contexts(
        self,
        items: list[dict[str, Any]],
        raw_notice_index: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[tuple[str, str], dict[str, Any]]:
        keys = {ntce_key(item) for item in items if ntce_key(item)[0]}
        bid_numbers = sorted({key[0] for key in keys})
        contexts: dict[tuple[str, str], dict[str, Any]] = {}

        announcement_rows = BidAnnouncement.objects.filter(
            bid_ntce_no__in=bid_numbers,
        ).values(
            'bid_ntce_no',
            'bid_ntce_ord',
            'presume_price',
            'success_lowest_rate',
        )
        for row in announcement_rows:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            if key not in keys:
                continue
            contexts[key] = {
                'presmptPrce': row['presume_price'],
                'sucsfbidLwltRate': row['success_lowest_rate'],
            }

        for key in keys:
            raw_notice = raw_notice_index.get(key)
            if raw_notice:
                merge_nonempty(contexts.setdefault(key, {}), raw_notice)
        return contexts

    def _write_summary(
        self,
        stats: dict[str, ReplayStats],
        context_summary: dict[str, int],
        *,
        dry_run: bool,
    ) -> None:
        self.stdout.write('복구 요약')
        self.stdout.write(
            '  공고 문맥: '
            f"파일 {context_summary['files']:,} / "
            f"JSON {context_summary['items']:,} / "
            f"고유키 {context_summary['keys']:,} / "
            f"무효 {context_summary['invalid']:,}"
        )
        for data_type in VALID_TYPES:
            if data_type not in stats:
                continue
            item = stats[data_type]
            common = (
                f'  {data_type}: 파일 {item.files:,} / JSON {item.source_items:,} / '
                f'매핑 {item.mapped_rows:,} / 고유키 {len(item.unique_keys):,} / '
                f'무효 {item.invalid_items:,} / 스킵 {item.skipped_items:,}'
            )
            if dry_run:
                self.stdout.write(common + ' DB 쓰기 0 (dry-run)')
            elif data_type == 'notices':
                self.stdout.write(
                    common
                    + f' 공고 신규 {item.created:,}·갱신 {item.updated:,} / '
                    + f'NOTICE 신규 {item.secondary_created:,}·갱신 {item.secondary_updated:,}'
                )
            else:
                extra = (
                    f' 신규 {item.created:,}·갱신 {item.updated:,} / '
                    f'문맥없음 {item.missing_context:,}'
                )
                if data_type == 'contracts':
                    action = '예정' if dry_run else '완료'
                    extra += (
                        f' / legacy 승격{action} {item.legacy_promoted:,}'
                        f'·중복정리{action} {item.legacy_removed:,}'
                    )
                self.stdout.write(common + extra)

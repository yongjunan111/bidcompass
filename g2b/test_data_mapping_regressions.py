from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from g2b.management.commands.fetch_contracts import (
    classify_notice_scope,
    matching_notice_items,
    merge_contract_items,
)
from g2b.models import BidAnnouncement, BidContract, BidResult
from g2b.services.api_control import ApiRateLimitError, ApiRequestError
from g2b.services.g2b_construction_client import (
    fetch_construction_notices_by_no,
    fetch_notice_license_limits,
)
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_CONTRACT_NO,
    bulk_upsert,
    classify_license_limit_scope,
    industry_text_matches_service,
    map_contract_item_to_bid_contract,
    map_notice_to_announcement,
    map_successful_bid_to_result,
)


def raw_tree_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob('*')
        if path.is_file()
    }


class NoticeMappingRegressionTests(SimpleTestCase):
    def test_notice_uses_detail_url_before_legacy_url(self):
        row = map_notice_to_announcement(
            {
                'bidNtceNo': 'R26BK00000001',
                'bidNtceOrd': '000',
                'bidNtceDtlUrl': 'https://example.test/detail',
                'bidNtceUrl': 'https://example.test/legacy',
            }
        )

        self.assertEqual(row['bid_ntce_url'], 'https://example.test/detail')

    def test_notice_falls_back_to_legacy_url(self):
        row = map_notice_to_announcement(
            {
                'bidNtceNo': 'R26BK00000002',
                'bidNtceOrd': '000',
                'bidNtceUrl': 'https://example.test/legacy',
            }
        )

        self.assertEqual(row['bid_ntce_url'], 'https://example.test/legacy')


class ContractMappingRegressionTests(SimpleTestCase):
    def test_real_contract_keys_and_notice_context_fill_missing_columns(self):
        item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000100',
            'bidNtceOrd': '000',
            'bidNtceNm': '계약 원본 키 회귀 테스트',
            'cntrctNo': 'R26TA00001000',
            'cntrctOrd': '02',
            'cntrctCnclsMthdNm': '제한경쟁',
            'cntrctCnclsSttusNm': '총액계약',
            'cntrctCnclsDate': '2026-08-29',
            'opengDate': '2026-08-20',
            'cntrctInsttNm': '공고기관',
            'cntrctInsttCd': '1000000',
            'dmndInsttNm': '수요기관',
            'dmndInsttCd': '2000000',
            'rprsntCorpNm': '테스트건설',
            'rprsntCorpBizrno': '1234567890',
            'cntrctAmt': '456000000',
        }
        context = {
            'ntce_date': '20260810',
            'presume_price': 500_000_000,
            'procurement_method': '일반경쟁',
            'bid_method': '전자입찰',
            'win_method': '적격심사',
            'std_contract_method': '일반경쟁',
        }

        row = map_contract_item_to_bid_contract(item, context)

        self.assertEqual(row['contract_ord'], '02')
        self.assertEqual(row['ntce_date'], '20260810')
        self.assertEqual(row['presume_price'], 500_000_000)
        self.assertEqual(row['procurement_method'], '제한경쟁')
        self.assertEqual(row['std_contract_method'], '제한경쟁')
        self.assertEqual(row['bid_method'], '전자입찰')
        self.assertEqual(row['win_method'], '적격심사')
        self.assertEqual(row['contract_amt'], 456_000_000)

    def test_contract_context_is_used_when_contract_method_is_absent(self):
        row = map_contract_item_to_bid_contract(
            {
                'bidNtceNo': 'R26BK00000101',
                'bidNtceOrd': '000',
                'cntrctNo': 'R26TA00001001',
                'cntrctOrd': '00',
            },
            {
                'procurement_method': '수의계약',
                'std_contract_method': '수의계약',
            },
        )

        self.assertEqual(row['procurement_method'], '수의계약')
        self.assertEqual(row['std_contract_method'], '수의계약')

    def test_official_notice_license_context_overrides_generic_contract_text(self):
        row = map_contract_item_to_bid_contract(
            {
                'bidNtceNo': 'R26BK00000105',
                'bidNtceOrd': '000',
                'cntrctNo': 'R26TA00001005',
                'cntrctOrd': '00',
                'bidprcPsblIndstrytyNm': '실내건축공사업/4990',
            },
            {'license_limit_list': '건축공사업/0002'},
        )

        self.assertEqual(row['license_limit_list'], '건축공사업/0002')

    def test_indoor_architecture_is_not_general_architecture(self):
        self.assertFalse(
            industry_text_matches_service('실내건축공사업', '건축공사업')
        )
        self.assertTrue(
            industry_text_matches_service(
                '실내건축공사업, 건축공사업(0002)',
                '건축공사업',
            )
        )
        self.assertTrue(
            industry_text_matches_service(
                '실내건축공사업/4990, 건축공사업/0002',
                '건축공사업',
            )
        )
        self.assertTrue(
            industry_text_matches_service(
                '실내건축공사업, 건축공사업',
                '건축공사업',
            )
        )

    def test_license_scope_requires_exact_construction_row(self):
        items = [
            {
                'bidNtceNo': 'R26BK00000103',
                'bidNtceOrd': '000',
                'bsnsDivNm': '',
                'lcnsLmtNm': '건축공사업/0002',
            },
            {
                'bidNtceNo': 'R26BK00000103',
                'bidNtceOrd': '001',
                'bsnsDivNm': '공사',
                'lcnsLmtNm': '건축공사업/0002',
            },
        ]

        self.assertEqual(
            classify_license_limit_scope(
                items,
                'R26BK00000103',
                '000',
                '건축공사업',
            ),
            'unknown',
        )

    def test_license_scope_uses_all_official_industry_text_fields(self):
        item = {
            'bidNtceNo': 'R26BK00000104',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
            'permsnIndstrytyList': '건축공사업/0002',
            'indstrytyMfrcFldList': '',
        }

        self.assertEqual(
            classify_license_limit_scope(
                [item],
                'R26BK00000104',
                '000',
                '건축공사업',
            ),
            'matched',
        )

    def test_queued_contract_history_merges_orders_without_loss(self):
        common = {
            'bidNtceNo': 'R26BK00000102',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000102',
        }
        merged = merge_contract_items(
            [{**common, 'cntrctOrd': '00', 'cntrctAmt': '100'}],
            [
                {**common, 'cntrctOrd': '00', 'cntrctAmt': '110'},
                {**common, 'cntrctOrd': '01', 'cntrctAmt': '120'},
            ],
        )

        self.assertEqual(
            {
                row['cntrctOrd']: row['cntrctAmt']
                for row in merged
            },
            {'00': '110', '01': '120'},
        )

    def test_queued_contract_merge_preserves_rich_fields_from_sparse_refresh(self):
        common = {
            'bidNtceNo': 'R26BK00000106',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000106',
            'cntrctOrd': '00',
        }
        merged = merge_contract_items(
            [{
                **common,
                'bidNtceNm': '기존 공고명',
                'rprsntCorpNm': '기존 업체',
                'cntrctAmt': '100',
                'cntrctCnclsSttusNm': '기존 상태',
            }],
            [{
                **common,
                'bidNtceNm': '',
                'rprsntCorpNm': None,
                'cntrctAmt': '110',
            }],
        )

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['bidNtceNm'], '기존 공고명')
        self.assertEqual(merged[0]['rprsntCorpNm'], '기존 업체')
        self.assertEqual(merged[0]['cntrctAmt'], '110')
        self.assertEqual(merged[0]['cntrctCnclsSttusNm'], '기존 상태')


class WinningBidRateRegressionTests(SimpleTestCase):
    def test_official_notice_floor_rate_supplements_result(self):
        row = map_successful_bid_to_result(
            {
                'bidNtceNo': 'R26BK00000200',
                'bidNtceOrd': '000',
                'sucsfbidRate': '90.1234',
            },
            {
                'presmptPrce': '100000000',
                'sucsfbidLwltRate': '89.745',
            },
        )

        self.assertEqual(row['success_lowest_rate'], Decimal('89.745'))
        self.assertEqual(row['presume_price'], 100_000_000)

    def test_result_official_floor_rate_takes_priority(self):
        row = map_successful_bid_to_result(
            {
                'bidNtceNo': 'R26BK00000201',
                'bidNtceOrd': '000',
                'sucsfbidLwltRate': '88.745',
            },
            {'sucsfbidLwltRate': '89.745'},
        )

        self.assertEqual(row['success_lowest_rate'], Decimal('88.745'))

    def test_bid_rate_is_not_misused_as_floor_rate(self):
        row = map_successful_bid_to_result(
            {
                'bidNtceNo': 'R26BK00000202',
                'bidNtceOrd': '000',
                'sucsfbidRate': '99.9999',
            },
            {'sucsfbidLwltRate': ''},
        )

        self.assertIsNone(row['success_lowest_rate'])
        self.assertEqual(row['bid_rate'], Decimal('99.9999'))


class ContractBackfillValidationTests(SimpleTestCase):
    def test_blank_general_license_needs_dedicated_license_evidence(self):
        item = {
            'bidNtceNo': 'R26BK99999998',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }

        self.assertEqual(
            classify_notice_scope(item, '건축공사업'),
            'unknown',
        )
        self.assertEqual(
            classify_notice_scope(item, '건축공사업', 'matched'),
            'eligible',
        )
        self.assertEqual(
            classify_notice_scope(item, '건축공사업', 'rejected'),
            'ineligible',
        )

        item['mainCnsttyNm'] = '실내건축공사업/4990'
        self.assertEqual(
            classify_notice_scope(item, '건축공사업', 'unknown'),
            'unknown',
        )

    def test_only_exact_notice_number_and_order_are_accepted(self):
        unrelated = [
            {
                'bidNtceNo': f'R26BK{i:08d}',
                'bidNtceOrd': '000',
            }
            for i in range(10)
        ]
        unrelated.append(
            {
                'bidNtceNo': 'R26BK99999999',
                'bidNtceOrd': '001',
            }
        )

        matched = matching_notice_items(
            unrelated,
            'R26BK99999999',
            '000',
        )

        self.assertEqual(matched, [])

    @patch('g2b.services.g2b_construction_client.httpx.Client')
    @patch('g2b.services.g2b_construction_client.request_json')
    def test_number_lookup_uses_non_pps_search_operation(
        self,
        mock_request_json,
        _mock_client,
    ):
        mock_request_json.return_value = {
            'response': {
                'body': {'items': {'item': []}, 'totalCount': 0}
            }
        }

        fetch_construction_notices_by_no('R26BK99999999', '000')

        request_kwargs = mock_request_json.call_args.kwargs
        self.assertEqual(
            request_kwargs['operation'],
            'getBidPblancListInfoCnstwk',
        )
        self.assertEqual(request_kwargs['params']['inqryDiv'], '2')
        self.assertEqual(
            request_kwargs['params']['bidNtceNo'],
            'R26BK99999999',
        )
        self.assertNotIn('bidNtceOrd', request_kwargs['params'])
        self.assertNotIn('indstrytyNm', request_kwargs['params'])

    @patch('g2b.services.g2b_construction_client.httpx.Client')
    @patch('g2b.services.g2b_construction_client.request_json')
    def test_license_lookup_uses_documented_exact_parameters(
        self,
        mock_request_json,
        _mock_client,
    ):
        mock_request_json.return_value = {
            'response': {
                'body': {'items': {'item': []}, 'totalCount': 0}
            }
        }

        fetch_notice_license_limits('R26BK99999999', '000')

        request_kwargs = mock_request_json.call_args.kwargs
        self.assertEqual(
            request_kwargs['operation'],
            'getBidPblancListInfoLicenseLimit',
        )
        self.assertEqual(request_kwargs['params']['inqryDiv'], '2')
        self.assertEqual(
            request_kwargs['params']['bidNtceNo'],
            'R26BK99999999',
        )
        self.assertEqual(request_kwargs['params']['bidNtceOrd'], '000')


class BulkUpsertRegressionTests(TestCase):
    def test_daily_notice_update_preserves_collection_status_and_timestamps(self):
        checked_at = timezone.now() - timedelta(hours=1)
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000300',
            bid_ntce_ord='000',
            bid_ntce_nm='갱신 전',
            user_doc_no='KEEP-ME',
            a_value_status='confirmed',
            base_amount_status='checked_missing',
            a_value_checked_at=checked_at,
            base_amount_checked_at=checked_at,
        )
        daily_row = map_notice_to_announcement(
            {
                'bidNtceNo': 'R26BK00000300',
                'bidNtceOrd': '000',
                'bidNtceNm': '갱신 후',
                'bidNtceDtlUrl': 'https://example.test/notice/300',
            }
        )

        created, updated = bulk_upsert(
            BidAnnouncement,
            [daily_row],
            unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
        )

        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000300',
            bid_ntce_ord='000',
        )
        self.assertEqual((created, updated), (0, 1))
        self.assertEqual(announcement.bid_ntce_nm, '갱신 후')
        self.assertEqual(announcement.a_value_status, 'confirmed')
        self.assertEqual(announcement.base_amount_status, 'checked_missing')
        self.assertEqual(announcement.a_value_checked_at, checked_at)
        self.assertEqual(announcement.base_amount_checked_at, checked_at)
        self.assertEqual(announcement.user_doc_no, 'KEEP-ME')

    def test_contract_order_is_part_of_upsert_identity(self):
        common = {
            'bid_ntce_no': 'R26BK00000301',
            'bid_ntce_ord': '000',
            'contract_no': 'R26TA00000301',
        }

        created, updated = bulk_upsert(
            BidContract,
            [
                {**common, 'contract_ord': '00', 'contract_amt': 100},
                {**common, 'contract_ord': '01', 'contract_amt': 120},
            ],
            unique_fields=[
                'bid_ntce_no',
                'bid_ntce_ord',
                'contract_no',
                'contract_ord',
            ],
        )

        rows = BidContract.objects.filter(**common).order_by('contract_ord')
        self.assertEqual((created, updated), (2, 0))
        self.assertEqual(
            list(rows.values_list('contract_ord', 'contract_amt')),
            [('00', 100), ('01', 120)],
        )


class UiIndustryScopeRegressionTests(TestCase):
    def test_slash_0002_remains_visible_with_indoor_architecture_text(self):
        from g2b.ui_api import _eligible_contract_queryset

        contract = BidContract.objects.create(
            bid_ntce_no='R26BK00000302',
            bid_ntce_ord='000',
            bid_ntce_nm='일반건축 허용 공고',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list=(
                '실내건축공사업/4990, 건축공사업/0002'
            ),
        )

        self.assertTrue(
            _eligible_contract_queryset().filter(pk=contract.pk).exists()
        )

    def test_confirmed_announcement_scope_allows_blank_contract_license(self):
        from g2b.ui_api import _eligible_contract_queryset

        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000303',
            bid_ntce_ord='000',
            bid_ntce_nm='서버 필터로 확인된 공고',
            presume_price=500_000_000,
            service_scope_confirmed=True,
        )
        contract = BidContract.objects.create(
            bid_ntce_no='R26BK00000303',
            bid_ntce_ord='000',
            bid_ntce_nm='서버 필터로 확인된 공고',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='',
        )

        self.assertTrue(
            _eligible_contract_queryset().filter(pk=contract.pk).exists()
        )


class ContractCommandRegressionTests(TestCase):
    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_announcement_official_license_beats_stale_notice_context(self):
        key = ('R26BK00000449', '000')
        BidAnnouncement.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
            service_scope_confirmed=True,
        )
        BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='실내건축공사업/4990',
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'cntrctNo': 'R26TA00000449',
            'cntrctOrd': '00',
            'bidprcPsblIndstrytyNm': '실내건축공사업/4990',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
        ) as exact_fetch:
            call_command('fetch_contracts', '--days=1', stdout=StringIO())

        exact_fetch.assert_not_called()
        actual = BidContract.objects.get(
            bid_ntce_no=key[0],
            contract_no='R26TA00000449',
        )
        self.assertEqual(
            actual.license_limit_list,
            '건축공사업/0002',
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_license_api_evidence_fills_notice_and_real_contracts(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000450',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000450',
            'bidNtceOrd': '000',
            'bidNtceNm': '',
            'cntrctNo': 'R26TA00000450',
            'cntrctOrd': '00',
            'bidprcPsblIndstrytyNm': '실내건축공사업/4990',
            'rprsntCorpNm': '',
            'cntrctAmt': '',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000450',
            'bidNtceOrd': '000',
            'bidNtceNm': '면허 보충 공고',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000450',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '',
            'permsnIndstrytyList': '건축공사업/0002',
            'indstrytyMfrcFldList': '',
        }
        BidContract.objects.create(
            bid_ntce_no='R26BK00000450',
            bid_ntce_ord='000',
            bid_ntce_nm='기존 계약명',
            contract_no='R26TA00000450',
            contract_ord='00',
            procurement_type='공사',
            company_nm='기존 업체',
            contract_amt=450_000_000,
            license_limit_list='기존 근거',
        )

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            return_value=[license_item],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            call_command('fetch_contracts', '--days=1', stdout=StringIO())
            checkpoint = json.loads(
                (
                    Path(temp_dir)
                    / 'notice_backfill_checkpoints'
                    / 'checkpoint_R26BK00000450_000.json'
                ).read_text(encoding='utf-8')
            )

        license_fetch.assert_called_once_with('R26BK00000450', '000')
        self.assertTrue(checkpoint['licenseCheckedAt'])
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000450',
            bid_ntce_ord='000',
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertIn('건축공사업/0002', announcement.license_limit_list)
        contracts = BidContract.objects.filter(
            bid_ntce_no='R26BK00000450',
            bid_ntce_ord='000',
        )
        self.assertEqual(contracts.count(), 2)
        self.assertTrue(
            all(
                '건축공사업/0002' in value
                for value in contracts.values_list(
                    'license_limit_list',
                    flat=True,
                )
            )
        )
        real_contract = contracts.get(contract_no='R26TA00000450')
        self.assertEqual(real_contract.bid_ntce_nm, '기존 계약명')
        self.assertEqual(real_contract.company_nm, '기존 업체')
        self.assertEqual(real_contract.contract_amt, 450_000_000)
        self.assertNotIn('실내건축공사업/4990', real_contract.license_limit_list)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_official_license_match_overrides_general_nonmatch(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000451',
            bid_ntce_ord='000',
            presume_price=None,
            license_limit_list='실내건축공사업/4990',
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000451',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000451',
            'cntrctOrd': '00',
            'bidprcPsblIndstrytyNm': '실내건축공사업/4990',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000451',
            'bidNtceOrd': '000',
            'bidNtceNm': '일반 응답은 타업종',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '실내건축공사업/4990',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000451',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
            'permsnIndstrytyList': '건축공사업/0002',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            return_value=[license_item],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            call_command('fetch_contracts', '--days=1', stdout=StringIO())

        license_fetch.assert_called_once()
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000451',
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertIn('건축공사업/0002', announcement.license_limit_list)
        actual_contract = BidContract.objects.get(
            bid_ntce_no='R26BK00000451',
            contract_no='R26TA00000451',
        )
        self.assertIn('건축공사업/0002', actual_contract.license_limit_list)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_official_license_rejection_removes_stale_contract_false_positive(self):
        announcement = BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000454',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
            service_scope_confirmed=True,
        )
        actual_contract = BidContract.objects.create(
            bid_ntce_no='R26BK00000454',
            bid_ntce_ord='000',
            bid_ntce_nm='예전 오탐 계약',
            contract_no='R26TA00000454',
            contract_ord='00',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000454',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000454',
            'cntrctOrd': '00',
            'bidprcPsblIndstrytyNm': '건축공사업/0002',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000454',
            'bidNtceOrd': '000',
            'bidNtceNm': '전용 면허 비대상 공고',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000454',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            return_value=[license_item],
        ), patch('g2b.management.commands.fetch_contracts.time.sleep'):
            call_command('fetch_contracts', '--days=1', stdout=StringIO())

        announcement.refresh_from_db()
        actual_contract.refresh_from_db()
        self.assertFalse(announcement.service_scope_confirmed)
        self.assertEqual(
            announcement.license_limit_list,
            '실내건축공사업/4990',
        )
        self.assertEqual(
            actual_contract.license_limit_list,
            '실내건축공사업/4990',
        )
        from g2b.ui_api import _eligible_contract_queryset
        self.assertFalse(
            _eligible_contract_queryset().filter(
                pk=actual_contract.pk,
            ).exists()
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_empty_official_license_keeps_general_nonmatch_retryable(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000452',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000452',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000452',
            'cntrctOrd': '00',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000452',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '실내건축공사업/4990',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            return_value=[],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            call_command('fetch_contracts', '--days=1', stdout=StringIO())
            state = json.loads(
                (Path(temp_dir) / '_notice_backfill_state.json').read_text(
                    encoding='utf-8'
                )
            )

        license_fetch.assert_called_once()
        self.assertEqual(
            state['R26BK00000452\t000']['status'],
            'missing',
        )
        self.assertFalse(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000452',
                contract_no='R26TA00000452',
            ).exists()
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_license_rate_limit_keeps_contract_queue_for_retry(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000453',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000453',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000453',
            'cntrctOrd': '00',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000453',
            'bidNtceOrd': '000',
            'bidNtceNm': '면허 429 재시도',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000453',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'permsnIndstrytyList': '건축공사업/0002',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ) as contract_fetch, patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ) as notice_fetch, patch(
            'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            side_effect=[
                ApiRateLimitError('호출 한도 초과'),
                [license_item],
            ],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())
            first_state = json.loads(
                (Path(temp_dir) / '_notice_backfill_state.json').read_text(
                    encoding='utf-8'
                )
            )
            self.assertIn('R26BK00000453\t000', first_state)

            call_command('fetch_contracts', '--days=1', stdout=StringIO())
            final_state = json.loads(
                (Path(temp_dir) / '_notice_backfill_state.json').read_text(
                    encoding='utf-8'
                )
            )

        # 두 번째 실행은 fetched_complete aggregate를 재생한다.
        contract_fetch.assert_called_once()
        self.assertEqual(notice_fetch.call_count, 1)
        self.assertEqual(license_fetch.call_count, 2)
        self.assertNotIn('R26BK00000453\t000', final_state)
        self.assertTrue(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000453',
                contract_no='R26TA00000453',
                license_limit_list__icontains='건축공사업/0002',
            ).exists()
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_terminal_rejected_contract_checkpoint_survives_reappearance(self):
        key = ('R26BK00000455', '000')
        BidAnnouncement.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            presume_price=500_000_000,
        )
        BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'cntrctNo': 'R26TA00000455',
            'cntrctOrd': '00',
        }
        stale_notice_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bidNtceNm': '일반 응답은 예전 대상 업종',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업/0002',
        }
        license_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
        }

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'notice_backfill_checkpoints'
                / 'checkpoint_R26BK00000455_000.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps({
                    'bidNtceNo': key[0],
                    'bidNtceOrd': key[1],
                    'checkedAt': '2026-08-29T20:30:00+09:00',
                    'licenseCheckedAt': '2026-08-21T20:30:00+09:00',
                    'noticeItems': [stale_notice_item],
                    'licenseLimitItems': [license_item],
                    'licenseLookupStatus': 'rejected',
                    'items': [{
                        **stale_notice_item,
                        'mainCnsttyNm': '실내건축공사업/4990',
                    }],
                }, ensure_ascii=False),
                encoding='utf-8',
            )
            with patch(
                'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
                return_value=[contract_item],
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            ) as notice_fetch, patch(
                'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            ) as license_fetch, patch(
                'g2b.management.commands.fetch_contracts.time.sleep',
            ):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())

            saved_checkpoint = json.loads(
                checkpoint_path.read_text(encoding='utf-8')
            )

        notice_fetch.assert_not_called()
        license_fetch.assert_not_called()
        self.assertEqual(
            saved_checkpoint['licenseLookupStatus'],
            'rejected',
        )
        self.assertEqual(
            saved_checkpoint['licenseCheckedAt'],
            '2026-08-21T20:30:00+09:00',
        )
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
        )
        self.assertFalse(announcement.service_scope_confirmed)
        self.assertEqual(
            announcement.license_limit_list,
            '실내건축공사업/4990',
        )
        self.assertFalse(
            BidContract.objects.filter(
                bid_ntce_no=key[0],
                contract_no='R26TA00000455',
            ).exists()
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_terminal_matched_contract_checkpoint_survives_reappearance(self):
        key = ('R26BK00000456', '000')
        BidAnnouncement.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            presume_price=500_000_000,
        )
        BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'cntrctNo': 'R26TA00000456',
            'cntrctOrd': '00',
        }
        stale_notice_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bidNtceNm': '일반 응답은 예전 타업종',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '실내건축공사업/4990',
        }
        license_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bsnsDivNm': '공사',
            'permsnIndstrytyList': '건축공사업/0002',
        }

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'notice_backfill_checkpoints'
                / 'checkpoint_R26BK00000456_000.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps({
                    'bidNtceNo': key[0],
                    'bidNtceOrd': key[1],
                    'checkedAt': '2026-08-29T20:30:00+09:00',
                    'noticeItems': [stale_notice_item],
                    'licenseLimitItems': [license_item],
                    'licenseLookupStatus': 'matched',
                    'items': [{
                        **stale_notice_item,
                        'mainCnsttyNm': '건축공사업/0002',
                    }],
                }, ensure_ascii=False),
                encoding='utf-8',
            )
            with patch(
                'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
                return_value=[contract_item],
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            ) as notice_fetch, patch(
                'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
            ) as license_fetch, patch(
                'g2b.management.commands.fetch_contracts.time.sleep',
            ):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())

            saved_checkpoint = json.loads(
                checkpoint_path.read_text(encoding='utf-8')
            )

        notice_fetch.assert_not_called()
        license_fetch.assert_not_called()
        self.assertEqual(
            saved_checkpoint['licenseLookupStatus'],
            'matched',
        )
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertEqual(
            announcement.license_limit_list,
            '건축공사업/0002',
        )
        actual_contract = BidContract.objects.get(
            bid_ntce_no=key[0],
            contract_no='R26TA00000456',
        )
        self.assertEqual(
            actual_contract.license_limit_list,
            '건축공사업/0002',
        )

    def test_contract_pages_are_persisted_and_resumed_next_day_after_429(self):
        known_no = 'R26BK00000390'
        unknown_no = 'R26BK00000391'
        BidAnnouncement.objects.create(
            bid_ntce_no=known_no,
            bid_ntce_ord='000',
            presume_price=500_000_000,
            license_limit_list='건축공사업(0002)',
            service_scope_confirmed=True,
        )
        BidContract.objects.create(
            bid_ntce_no=known_no,
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
        )
        BidAnnouncement.objects.create(
            bid_ntce_no=unknown_no,
            bid_ntce_ord='000',
            presume_price=None,
        )
        known_contract_1 = {
            'bsnsDivNm': '공사',
            'bidNtceNo': known_no,
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000390',
            'cntrctOrd': '01',
            'cntrctAmt': '480000000',
        }
        unknown_contract = {
            'bsnsDivNm': '공사',
            'bidNtceNo': unknown_no,
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000391',
            'cntrctOrd': '00',
        }
        known_contract_2 = {
            **known_contract_1,
            'cntrctOrd': '02',
            'cntrctAmt': '490000000',
        }

        def response(items, total_count=3):
            return {
                'response': {
                    'header': {'resultCode': '00', 'resultMsg': 'NORMAL SERVICE.'},
                    'body': {
                        'totalCount': total_count,
                        'items': {'item': items},
                    },
                }
            }

        first_day = timezone.make_aware(datetime(2026, 8, 30, 14, 0))
        next_day = first_day + timedelta(days=1)

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.services.g2b_construction_client.request_json',
            side_effect=[
                response([known_contract_1, unknown_contract]),
                ApiRateLimitError('호출 한도 초과'),
                response([], 0),
                response([known_contract_2]),
            ],
        ) as request_mock, patch(
            'g2b.services.g2b_construction_client.time.sleep',
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
        ) as exact_fetch:
            with patch(
                'g2b.management.commands.fetch_contracts.timezone.localtime',
                return_value=first_day,
            ):
                with self.assertRaises(ApiRateLimitError):
                    call_command('fetch_contracts', '--days=1', stdout=StringIO())

            marker_paths = list(Path(temp_dir).glob('_fetch_incomplete_*.json'))
            self.assertEqual(len(marker_paths), 1)
            marker = json.loads(marker_paths[0].read_text(encoding='utf-8'))
            self.assertEqual(marker['next_page'], 2)
            page_one_path = (
                Path(temp_dir)
                / '_pages'
                / f"contracts_{marker['start_date']}_{marker['end_date']}"
                / marker['run_id']
                / 'page_000001.json'
            )
            self.assertEqual(
                json.loads(page_one_path.read_text(encoding='utf-8')),
                {
                    'version': 2,
                    'page_no': 1,
                    'total_count': 3,
                    'items': [known_contract_1, unknown_contract],
                },
            )
            self.assertTrue(
                BidContract.objects.filter(
                    bid_ntce_no=known_no,
                    contract_no='R26TA00000390',
                    contract_ord='01',
                ).exists()
            )
            queue = json.loads(
                (Path(temp_dir) / '_notice_backfill_state.json').read_text(
                    encoding='utf-8'
                )
            )
            self.assertIn(f'{unknown_no}\t000', queue)
            self.assertEqual(exact_fetch.call_count, 0)

            marker_before_dry_run = marker_paths[0].read_bytes()
            page_before_dry_run = page_one_path.read_bytes()
            with patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
                return_value=[],
            ) as dry_run_fetch, patch(
                'g2b.management.commands.fetch_contracts.timezone.localtime',
                return_value=first_day,
            ):
                call_command(
                    'fetch_contracts',
                    '--days=1',
                    '--max-backfill=0',
                    '--dry-run',
                    stdout=StringIO(),
                )
            self.assertIsNone(dry_run_fetch.call_args.kwargs['page_callback'])
            self.assertEqual(marker_paths[0].read_bytes(), marker_before_dry_run)
            self.assertEqual(page_one_path.read_bytes(), page_before_dry_run)

            # page 파일 저장 직후 marker 갱신 전에 죽은 상황도 page
            # envelope의 total_count로 복구해야 한다.
            crashed_marker = dict(marker)
            crashed_marker.pop('total_count', None)
            crashed_marker['next_page'] = 1
            crashed_marker['saved_items'] = 0
            marker_paths[0].write_text(
                json.dumps(crashed_marker, ensure_ascii=False),
                encoding='utf-8',
            )

            with patch(
                'g2b.management.commands.fetch_contracts.timezone.localtime',
                return_value=next_day,
            ):
                with self.assertRaises(ApiRequestError):
                    call_command(
                        'fetch_contracts',
                        '--days=1',
                        '--max-backfill=0',
                        stdout=StringIO(),
                    )
                resumed_marker = json.loads(
                    marker_paths[0].read_text(encoding='utf-8')
                )
                self.assertEqual(resumed_marker['total_count'], 3)
                # 남은 이전 범위만 완료하므로, 요청 범위는 재실행하도록 오류로 알린다.
                with self.assertRaisesMessage(CommandError, '재실행이 필요해요'):
                    call_command(
                        'fetch_contracts',
                        '--days=1',
                        '--max-backfill=0',
                        stdout=StringIO(),
                    )

            self.assertEqual(
                [
                    call.kwargs['params']['pageNo']
                    for call in request_mock.call_args_list
                ],
                [1, 2, 2, 2],
            )
            resumed_params = request_mock.call_args_list[3].kwargs['params']
            self.assertEqual(
                resumed_params['cntrctCnclsBgnDate'],
                marker['start_date'],
            )
            self.assertEqual(
                resumed_params['cntrctCnclsEndDate'],
                marker['end_date'],
            )
            self.assertEqual(exact_fetch.call_count, 0)
            self.assertFalse(marker_paths[0].exists())
            aggregate_paths = list(Path(temp_dir).glob('contracts_*.json'))
            self.assertEqual(len(aggregate_paths), 1)
            self.assertEqual(
                json.loads(aggregate_paths[0].read_text(encoding='utf-8')),
                [known_contract_1, unknown_contract, known_contract_2],
            )

        self.assertTrue(
            BidContract.objects.filter(
                bid_ntce_no=known_no,
                contract_no='R26TA00000390',
                contract_ord='02',
            ).exists()
        )

    def test_completed_fetch_is_reapplied_without_api_until_db_commit(self):
        known_no = 'R26BK00000392'
        BidAnnouncement.objects.create(
            bid_ntce_no=known_no,
            bid_ntce_ord='000',
            presume_price=500_000_000,
            license_limit_list='건축공사업(0002)',
            service_scope_confirmed=True,
        )
        BidContract.objects.create(
            bid_ntce_no=known_no,
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': known_no,
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000392',
            'cntrctOrd': '01',
            'cntrctAmt': '480000000',
        }
        response = {
            'response': {
                'header': {'resultCode': '00', 'resultMsg': 'NORMAL SERVICE.'},
                'body': {
                    'totalCount': 1,
                    'items': {'item': [contract_item]},
                },
            }
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.services.g2b_construction_client.request_json',
            return_value=response,
        ) as request_mock, patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
        ) as exact_fetch:
            with patch(
                'g2b.management.commands.fetch_contracts.load_contract_backfill_state',
                side_effect=RuntimeError('DB 반영 직전 종료'),
            ):
                with self.assertRaisesRegex(RuntimeError, 'DB 반영 직전 종료'):
                    call_command(
                        'fetch_contracts',
                        '--days=1',
                        stdout=StringIO(),
                    )

            marker_paths = list(Path(temp_dir).glob('_fetch_incomplete_*.json'))
            self.assertEqual(len(marker_paths), 1)
            marker = json.loads(marker_paths[0].read_text(encoding='utf-8'))
            self.assertTrue(marker['fetched_complete'])
            self.assertEqual(marker['aggregate_items'], 1)
            aggregate_path = (
                Path(temp_dir)
                / f"contracts_{marker['start_date']}_{marker['end_date']}.json"
            )
            self.assertEqual(
                json.loads(aggregate_path.read_text(encoding='utf-8')),
                [contract_item],
            )
            page_path = (
                Path(temp_dir)
                / '_pages'
                / f"contracts_{marker['start_date']}_{marker['end_date']}"
                / marker['run_id']
                / 'page_000001.json'
            )
            self.assertTrue(page_path.exists())
            self.assertFalse(
                BidContract.objects.filter(
                    bid_ntce_no=known_no,
                    contract_no='R26TA00000392',
                ).exists()
            )

            call_command(
                'fetch_contracts',
                '--days=1',
                '--max-backfill=0',
                stdout=StringIO(),
            )

            self.assertEqual(request_mock.call_count, 1)
            self.assertEqual(exact_fetch.call_count, 0)
            self.assertTrue(
                BidContract.objects.filter(
                    bid_ntce_no=known_no,
                    contract_no='R26TA00000392',
                    contract_ord='01',
                ).exists()
            )
            self.assertFalse(marker_paths[0].exists())
            self.assertFalse(page_path.exists())

    def test_contract_command_uses_persisted_notice_context(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000400',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            service_scope_confirmed=True,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000400',
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            ntce_date='20260810',
            presume_price=500_000_000,
            procurement_method='일반경쟁',
            bid_method='전자입찰',
            win_method='적격심사',
            std_contract_method='일반경쟁',
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000400',
            'bidNtceOrd': '000',
            'bidNtceNm': '실계약',
            'cntrctNo': 'R26TA00000400',
            'cntrctOrd': '02',
            'cntrctAmt': '480000000',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ):
            call_command('fetch_contracts', '--days=1', stdout=StringIO())

        contract = BidContract.objects.get(
            bid_ntce_no='R26BK00000400',
            bid_ntce_ord='000',
            contract_no='R26TA00000400',
            contract_ord='02',
        )
        self.assertEqual(contract.ntce_date, '20260810')
        self.assertEqual(contract.presume_price, 500_000_000)
        self.assertEqual(contract.procurement_method, '일반경쟁')
        self.assertEqual(contract.bid_method, '전자입찰')
        self.assertEqual(contract.win_method, '적격심사')
        self.assertEqual(contract.std_contract_method, '일반경쟁')

    def test_mismatched_ten_row_backfill_response_is_not_persisted(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000401',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000401',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000401',
            'cntrctOrd': '00',
        }
        unrelated_notices = [
            {
                'bidNtceNo': f'R26BK88{i:06d}',
                'bidNtceOrd': '000',
            }
            for i in range(10)
        ]
        output = StringIO()

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=unrelated_notices,
        ), patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            with self.assertRaises(CommandError) as caught:
                call_command('fetch_contracts', '--days=1', stdout=output)

        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000401',
            bid_ntce_ord='000',
        )
        self.assertEqual(announcement.bid_ntce_nm, '')
        self.assertFalse(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000401',
                bid_ntce_ord='000',
            ).exists()
        )
        self.assertIn('요청키 불일치 응답 10건 무시', output.getvalue())
        self.assertEqual(str(caught.exception), '보조 조회 에러: 1건')

    def test_api_control_error_is_not_swallowed_by_backfill(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000402',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000402',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000402',
            'cntrctOrd': '00',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            side_effect=ApiRateLimitError('호출 한도 초과'),
        ), patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())

    def test_known_contract_is_saved_before_later_backfill_rate_limit(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000410',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            service_scope_confirmed=True,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000410',
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
        )
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000411',
            bid_ntce_ord='000',
            presume_price=None,
        )
        known_contract = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000410',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000410',
            'cntrctOrd': '01',
        }
        unknown_contract = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000411',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000411',
            'cntrctOrd': '00',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[known_contract, unknown_contract],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            side_effect=ApiRateLimitError('호출 한도 초과'),
        ), patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())

        self.assertTrue(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000410',
                contract_no='R26TA00000410',
                contract_ord='01',
            ).exists()
        )

    def test_explicitly_ineligible_backfill_is_cached(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000412',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000412',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000412',
            'cntrctOrd': '00',
        }
        ineligible_notice = {
            'bidNtceNo': 'R26BK00000412',
            'bidNtceOrd': '000',
            'presmptPrce': '10000000000',
            'sucsfbidMthdNm': '적격심사',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[ineligible_notice],
        ) as exact_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            call_command('fetch_contracts', '--days=1', stdout=StringIO())
            call_command('fetch_contracts', '--days=1', stdout=StringIO())

        exact_fetch.assert_called_once()

    def test_persisted_queue_recovers_all_contract_orders_after_window_moves(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000420',
            bid_ntce_ord='000',
            presume_price=None,
        )
        common = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000420',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000420',
        }
        contract_items = [
            {**common, 'cntrctOrd': '00', 'cntrctAmt': '100'},
            {**common, 'cntrctOrd': '01', 'cntrctAmt': '120'},
        ]
        eligible_notice = {
            'bidNtceNo': 'R26BK00000420',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업(0002)',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            side_effect=[contract_items, []],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[eligible_notice],
        ) as exact_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            call_command(
                'fetch_contracts',
                '--days=1',
                '--max-backfill=0',
                stdout=StringIO(),
            )
            self.assertEqual(exact_fetch.call_count, 0)
            call_command('fetch_contracts', '--days=1', stdout=StringIO())

            state = json.loads(
                (Path(temp_dir) / '_notice_backfill_state.json').read_text(
                    encoding='utf-8'
                )
            )

        exact_fetch.assert_called_once()
        self.assertEqual(state, {})
        real_contracts = BidContract.objects.filter(
            bid_ntce_no='R26BK00000420',
            contract_no='R26TA00000420',
        ).order_by('contract_ord')
        self.assertEqual(
            list(real_contracts.values_list('contract_ord', 'contract_amt')),
            [('00', 100), ('01', 120)],
        )
        self.assertTrue(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000420',
                contract_no=PLACEHOLDER_CONTRACT_NO,
            ).exists()
        )

    def test_success_before_next_rate_limit_is_committed_and_dequeued(self):
        for ntce_no in ('R26BK00000430', 'R26BK00000431'):
            BidAnnouncement.objects.create(
                bid_ntce_no=ntce_no,
                bid_ntce_ord='000',
                presume_price=None,
            )
        contract_items = [
            {
                'bsnsDivNm': '공사',
                'bidNtceNo': ntce_no,
                'bidNtceOrd': '000',
                'cntrctNo': ntce_no.replace('BK', 'TA'),
                'cntrctOrd': '00',
            }
            for ntce_no in ('R26BK00000430', 'R26BK00000431')
        ]
        first_notice = {
            'bidNtceNo': 'R26BK00000430',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업(0002)',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=contract_items,
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            side_effect=[
                [first_notice],
                ApiRateLimitError('호출 한도 초과'),
            ],
        ), patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())
            state = json.loads(
                (Path(temp_dir) / '_notice_backfill_state.json').read_text(
                    encoding='utf-8'
                )
            )

        self.assertNotIn('R26BK00000430\t000', state)
        self.assertIn('R26BK00000431\t000', state)
        self.assertTrue(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000430',
                contract_no='R26TA00000430',
                contract_ord='00',
            ).exists()
        )
        self.assertTrue(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000430',
                contract_no=PLACEHOLDER_CONTRACT_NO,
            ).exists()
        )

    def test_three_missing_checks_become_compact_unavailable_tombstone(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000440',
            bid_ntce_ord='000',
            presume_price=None,
        )
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000440',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000440',
            'cntrctOrd': '00',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
            return_value=[contract_item],
        ), patch(
            'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
            return_value=[],
        ) as exact_fetch, patch(
            'g2b.management.commands.fetch_contracts.time.sleep',
        ):
            state_path = Path(temp_dir) / '_notice_backfill_state.json'
            for attempt in range(3):
                call_command('fetch_contracts', '--days=1', stdout=StringIO())
                state = json.loads(state_path.read_text(encoding='utf-8'))
                entry = state['R26BK00000440\t000']
                if attempt < 2:
                    entry['checked_at'] = '2000-01-01T00:00:00+09:00'
                    state_path.write_text(
                        json.dumps(state),
                        encoding='utf-8',
                    )
            call_command('fetch_contracts', '--days=1', stdout=StringIO())
            state = json.loads(state_path.read_text(encoding='utf-8'))

        entry = state['R26BK00000440\t000']
        self.assertEqual(entry['status'], 'unavailable')
        self.assertEqual(entry['missing_attempts'], 3)
        self.assertNotIn('contract_items', entry)
        self.assertEqual(exact_fetch.call_count, 3)


class DryRunRawImmutabilityTests(TestCase):
    def test_announcement_dry_run_does_not_change_raw_tree(self):
        with TemporaryDirectory() as temp_dir:
            raw_root = Path(temp_dir)
            sentinel = raw_root / 'notices_existing.json'
            sentinel.write_bytes(b'original announcement raw')
            before = raw_tree_snapshot(raw_root)

            with patch(
                'g2b.management.commands.fetch_announcements.RAW_NOTICES_DIR',
                raw_root,
            ), patch(
                'g2b.management.commands.fetch_announcements.fetch_construction_notices',
                return_value=[],
            ):
                call_command(
                    'fetch_announcements',
                    '--days=1',
                    '--dry-run',
                    '--skip-detail',
                    stdout=StringIO(),
                )

            after = raw_tree_snapshot(raw_root)

        self.assertEqual(after, before)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_contract_dry_run_does_not_change_raw_or_checkpoint_tree(self):
        contract_item = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000499',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000499',
            'cntrctOrd': '00',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000499',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000499',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'permsnIndstrytyList': '건축공사업/0002',
        }
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000499',
            bid_ntce_ord='000',
            presume_price=None,
        )

        with TemporaryDirectory() as temp_dir:
            raw_root = Path(temp_dir)
            sentinel = (
                raw_root
                / 'notice_backfill_checkpoints'
                / 'checkpoint_existing.json'
            )
            sentinel.parent.mkdir(parents=True)
            sentinel.write_bytes(b'original contract checkpoint')
            before = raw_tree_snapshot(raw_root)

            with patch(
                'g2b.management.commands.fetch_contracts.RAW_CONTRACTS_DIR',
                raw_root,
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_contracts',
                return_value=[contract_item],
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_construction_notices_by_no',
                return_value=[notice_item],
            ), patch(
                'g2b.management.commands.fetch_contracts.fetch_notice_license_limits',
                return_value=[license_item],
            ), patch('g2b.management.commands.fetch_contracts.time.sleep'):
                call_command(
                    'fetch_contracts',
                    '--days=1',
                    '--dry-run',
                    stdout=StringIO(),
                )

            after = raw_tree_snapshot(raw_root)

        self.assertEqual(after, before)


class WinningBidCommandRegressionTests(TestCase):
    def test_winning_pages_resume_next_day_and_dry_run_leaves_raw_unchanged(self):
        first_item = {
            'bidNtceNo': 'R26BK00000480',
            'bidNtceOrd': '000',
            'bidwinnrNm': '첫페이지건설',
            'bidwinnrBizno': '9876543480',
            'sucsfbidAmt': '450000000',
        }
        second_item = {
            'bidNtceNo': 'R26BK00000481',
            'bidNtceOrd': '000',
            'bidwinnrNm': '둘째페이지건설',
            'bidwinnrBizno': '9876543481',
            'sucsfbidAmt': '460000000',
        }
        for item in (first_item, second_item):
            BidAnnouncement.objects.create(
                bid_ntce_no=item['bidNtceNo'],
                bid_ntce_ord='000',
                presume_price=500_000_000,
            )

        def response(items, total_count=2):
            return {
                'response': {
                    'header': {
                        'resultCode': '00',
                        'resultMsg': 'NORMAL SERVICE.',
                    },
                    'body': {
                        'totalCount': total_count,
                        'items': {'item': items},
                    },
                }
            }

        first_day = timezone.make_aware(datetime(2026, 8, 30, 14, 0))
        next_day = first_day + timedelta(days=1)
        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.services.g2b_construction_client.request_json',
            side_effect=[
                response([first_item]),
                ApiRateLimitError('호출 한도 초과'),
                response([], 0),
                response([second_item]),
            ],
        ) as request_mock, patch(
            'g2b.services.g2b_construction_client.time.sleep',
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
        ) as exact_fetch:
            with patch(
                'g2b.management.commands.fetch_winning_bids.timezone.localtime',
                return_value=first_day,
            ):
                with self.assertRaises(ApiRateLimitError):
                    call_command(
                        'fetch_winning_bids',
                        '--days=1',
                        stdout=StringIO(),
                    )

            marker_paths = list(
                Path(temp_dir).glob('_fetch_incomplete_*.json')
            )
            self.assertEqual(len(marker_paths), 1)
            marker = json.loads(
                marker_paths[0].read_text(encoding='utf-8')
            )
            self.assertEqual(marker['next_page'], 2)
            page_one_path = (
                Path(temp_dir)
                / '_pages'
                / (
                    f"winning_bids_{marker['start_key']}_"
                    f"{marker['end_key']}"
                )
                / marker['run_id']
                / 'page_000001.json'
            )
            self.assertEqual(
                json.loads(page_one_path.read_text(encoding='utf-8')),
                {
                    'version': 2,
                    'page_no': 1,
                    'total_count': 2,
                    'items': [first_item],
                },
            )
            self.assertTrue(
                BidResult.objects.filter(
                    bid_ntce_no=first_item['bidNtceNo'],
                    company_bizno='9876543480',
                ).exists()
            )
            exact_fetch.assert_not_called()

            before_dry_run = raw_tree_snapshot(Path(temp_dir))
            with patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[],
            ) as dry_run_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.timezone.localtime',
                return_value=first_day,
            ):
                call_command(
                    'fetch_winning_bids',
                    '--days=1',
                    '--dry-run',
                    stdout=StringIO(),
                )
            self.assertIsNone(
                dry_run_fetch.call_args.kwargs['page_callback']
            )
            self.assertEqual(
                raw_tree_snapshot(Path(temp_dir)),
                before_dry_run,
            )

            crashed_marker = dict(marker)
            crashed_marker.pop('total_count', None)
            crashed_marker['next_page'] = 1
            crashed_marker['saved_items'] = 0
            marker_paths[0].write_text(
                json.dumps(crashed_marker, ensure_ascii=False),
                encoding='utf-8',
            )

            with patch(
                'g2b.management.commands.fetch_winning_bids.timezone.localtime',
                return_value=next_day,
            ):
                with self.assertRaises(ApiRequestError):
                    call_command(
                        'fetch_winning_bids',
                        '--days=1',
                        stdout=StringIO(),
                    )
                resumed_marker = json.loads(
                    marker_paths[0].read_text(encoding='utf-8')
                )
                self.assertEqual(resumed_marker['total_count'], 2)
                # 남은 이전 범위만 완료하므로, 요청 범위는 재실행하도록 오류로 알린다.
                with self.assertRaisesMessage(CommandError, '재실행이 필요해요'):
                    call_command(
                        'fetch_winning_bids',
                        '--days=1',
                        stdout=StringIO(),
                    )

            self.assertEqual(
                [
                    call.kwargs['params']['pageNo']
                    for call in request_mock.call_args_list
                ],
                [1, 2, 2, 2],
            )
            resumed_params = request_mock.call_args_list[3].kwargs['params']
            self.assertEqual(
                resumed_params['inqryBgnDt'],
                marker['start_datetime'],
            )
            self.assertEqual(
                resumed_params['inqryEndDt'],
                marker['end_datetime'],
            )
            self.assertFalse(marker_paths[0].exists())
            aggregate_path = (
                Path(temp_dir)
                / (
                    f"winning_bids_{marker['start_key']}_"
                    f"{marker['end_key']}.json"
                )
            )
            self.assertEqual(
                json.loads(aggregate_path.read_text(encoding='utf-8')),
                [first_item, second_item],
            )

        self.assertTrue(
            BidResult.objects.filter(
                bid_ntce_no=second_item['bidNtceNo'],
                company_bizno='9876543481',
            ).exists()
        )

    def test_completed_winning_fetch_replays_without_api_after_db_failure(self):
        result_item = {
            'bidNtceNo': 'R26BK00000482',
            'bidNtceOrd': '000',
            'bidwinnrNm': '재생건설',
            'bidwinnrBizno': '9876543482',
            'sucsfbidAmt': '470000000',
        }
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000482',
            bid_ntce_ord='000',
            presume_price=500_000_000,
        )
        response = {
            'response': {
                'header': {
                    'resultCode': '00',
                    'resultMsg': 'NORMAL SERVICE.',
                },
                'body': {
                    'totalCount': 1,
                    'items': {'item': [result_item]},
                },
            }
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.services.g2b_construction_client.request_json',
            return_value=response,
        ) as request_mock, patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
        ) as exact_fetch:
            with patch(
                'g2b.management.commands.fetch_winning_bids.bulk_upsert',
                side_effect=RuntimeError('DB 반영 직전 종료'),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    'DB 반영 직전 종료',
                ):
                    call_command(
                        'fetch_winning_bids',
                        '--days=1',
                        stdout=StringIO(),
                    )

            marker_paths = list(
                Path(temp_dir).glob('_fetch_incomplete_*.json')
            )
            self.assertEqual(len(marker_paths), 1)
            marker = json.loads(
                marker_paths[0].read_text(encoding='utf-8')
            )
            self.assertTrue(marker['fetched_complete'])
            self.assertEqual(marker['aggregate_items'], 1)

            call_command(
                'fetch_winning_bids',
                '--days=1',
                stdout=StringIO(),
            )

            self.assertEqual(request_mock.call_count, 1)
            exact_fetch.assert_not_called()
            self.assertFalse(marker_paths[0].exists())
            self.assertTrue(
                BidResult.objects.filter(
                    bid_ntce_no='R26BK00000482',
                    company_bizno='9876543482',
                ).exists()
            )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_license_empty_response_becomes_terminal_after_three_attempts(self):
        key = ('R26BK00000483', '000')
        result_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bidwinnrNm': '면허빈값건설',
            'bidwinnrBizno': '9876543483',
            'sucsfbidAmt': '470000000',
        }
        notice_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            side_effect=[[result_item], [], [], [result_item]],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ) as notice_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            return_value=[],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / f'checkpoint_{key[0]}_{key[1]}.json'
            )
            for attempt in range(3):
                call_command(
                    'fetch_winning_bids',
                    '--days=1',
                    stdout=StringIO(),
                )
                checkpoint = json.loads(
                    checkpoint_path.read_text(encoding='utf-8')
                )
                self.assertEqual(
                    checkpoint['licenseMissingAttempts'],
                    attempt + 1,
                )
                if attempt < 2:
                    checkpoint['retryAfter'] = (
                        '2000-01-01T00:00:00+09:00'
                    )
                    checkpoint_path.write_text(
                        json.dumps(checkpoint, ensure_ascii=False),
                        encoding='utf-8',
                    )

            self.assertEqual(
                checkpoint['licenseLookupStatus'],
                'unavailable',
            )
            self.assertNotIn('retryAfter', checkpoint)

            # 낙찰 window에 같은 키가 다시 들어와도
            # terminal checkpoint를 유지하고 면허 API는 다시 안 부른다.
            announcement = BidAnnouncement.objects.get(
                bid_ntce_no=key[0],
                bid_ntce_ord=key[1],
            )
            announcement.winning_enrichment_checked_at = (
                timezone.now() - timedelta(days=3)
            )
            announcement.presume_price = None
            announcement.save(
                update_fields=[
                    'winning_enrichment_checked_at',
                    'presume_price',
                ]
            )
            call_command(
                'fetch_winning_bids',
                '--days=1',
                stdout=StringIO(),
            )
            terminal_checkpoint = json.loads(
                checkpoint_path.read_text(encoding='utf-8')
            )

        self.assertEqual(license_fetch.call_count, 3)
        self.assertEqual(
            terminal_checkpoint['licenseLookupStatus'],
            'unavailable',
        )
        # 첫 실행만 일반 exact를 부르고, 면허 재시도는
        # 저장된 noticeItems를 쓴다. terminal 후 재표시는
        # 가격 콜다운을 수동으로 넘겼으니 한 번 더 정확 조회한다.
        self.assertEqual(notice_fetch.call_count, 2)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_winning_dry_run_preserves_every_raw_file(self):
        result_item = {
            'bidNtceNo': 'R26BK00000484',
            'bidNtceOrd': '000',
            'bidwinnrNm': '드라이런건설',
            'bidwinnrBizno': '9876543484',
            'sucsfbidAmt': '470000000',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000484',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        with TemporaryDirectory() as temp_dir:
            raw_root = Path(temp_dir)
            seeded_files = {
                'winning_bids_old.json': b'old aggregate',
                'notices_enrichment_old.json': b'old enrichment',
                '_fetch_incomplete_old.json': b'old marker bytes',
                '_pages/old/page_000001.json': b'old page bytes',
                'enrichment_checkpoints/checkpoint_old.json': b'old checkpoint',
            }
            for relative_path, content in seeded_files.items():
                path = raw_root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            before = raw_tree_snapshot(raw_root)

            with patch(
                'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
                raw_root,
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[result_item],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
                return_value=[notice_item],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
                return_value=[],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.time.sleep',
            ):
                call_command(
                    'fetch_winning_bids',
                    '--days=1',
                    '--dry-run',
                    stdout=StringIO(),
                )

            after = raw_tree_snapshot(raw_root)

        self.assertEqual(after, before)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_official_rejected_license_replaces_stale_building_evidence(self):
        from g2b.ui_api import _eligible_contract_queryset

        key = ('R26BK00000485', '000')
        notice_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업/0002',
        }
        rejected_license_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
            'permsnIndstrytyList': '',
            'indstrytyMfrcFldList': '',
        }
        BidAnnouncement.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
            service_scope_confirmed=True,
        )
        placeholder = BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            bid_ntce_nm='전용 면허 rejected 테스트',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
        )
        actual = BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no='R26TA00000485',
            contract_ord='00',
            bid_ntce_nm='전용 면허 rejected 테스트',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
        )
        checkpoint = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'checkedAt': '2026-08-20T10:00:00+09:00',
            'noticeItems': [notice_item],
            'items': [],
            'licenseLimitItems': [rejected_license_item],
            'licenseLookupStatus': 'pending_persist',
        }

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / f'checkpoint_{key[0]}_{key[1]}.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(checkpoint, ensure_ascii=False),
                encoding='utf-8',
            )
            with patch(
                'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            ) as notice_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            ) as license_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.time.sleep',
            ):
                call_command(
                    'fetch_winning_bids',
                    '--days=1',
                    stdout=StringIO(),
                )

        notice_fetch.assert_not_called()
        license_fetch.assert_not_called()
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
        )
        placeholder.refresh_from_db()
        actual.refresh_from_db()
        self.assertFalse(announcement.service_scope_confirmed)
        self.assertEqual(
            announcement.license_limit_list,
            '실내건축공사업/4990',
        )
        self.assertEqual(
            placeholder.license_limit_list,
            '실내건축공사업/4990',
        )
        self.assertEqual(
            actual.license_limit_list,
            '실내건축공사업/4990',
        )
        self.assertFalse(
            _eligible_contract_queryset().filter(pk=actual.pk).exists()
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_terminal_rejected_checkpoint_stays_authoritative_on_reappearance(self):
        key = ('R26BK00000486', '000')
        result_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bidwinnrNm': '재등장건설',
            'bidwinnrBizno': '9876543486',
            'sucsfbidAmt': '470000000',
        }
        general_notice = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업/0002',
        }
        rejected_license = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
        }
        BidAnnouncement.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            presume_price=None,
            license_limit_list='건축공사업/0002',
            service_scope_confirmed=True,
            winning_enrichment_checked_at=(
                timezone.now() - timedelta(days=3)
            ),
        )
        contract = BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no='R26TA00000486',
            contract_ord='00',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
        )

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / 'checkpoint_R26BK00000486_000.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps({
                    'bidNtceNo': key[0],
                    'bidNtceOrd': key[1],
                    'checkedAt': '2026-08-20T10:00:00+09:00',
                    'licenseCheckedAt': '2026-08-20T09:55:00+09:00',
                    'noticeItems': [general_notice],
                    'licenseLimitItems': [rejected_license],
                    'licenseLookupStatus': 'rejected',
                    'items': [{
                        **general_notice,
                        'mainCnsttyNm': '실내건축공사업/4990',
                    }],
                }, ensure_ascii=False),
                encoding='utf-8',
            )
            with patch(
                'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[result_item],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
                return_value=[general_notice],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            ) as license_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.time.sleep',
            ):
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            saved_checkpoint = json.loads(
                checkpoint_path.read_text(encoding='utf-8')
            )

        license_fetch.assert_not_called()
        contract.refresh_from_db()
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
        )
        self.assertFalse(announcement.service_scope_confirmed)
        self.assertEqual(
            contract.license_limit_list,
            '실내건축공사업/4990',
        )
        self.assertEqual(
            saved_checkpoint['licenseLookupStatus'],
            'rejected',
        )
        self.assertEqual(
            saved_checkpoint['licenseCheckedAt'],
            '2026-08-20T09:55:00+09:00',
        )

    def test_partial_db_notice_context_is_supplemented_from_api(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000500',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            success_lowest_rate=None,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000500',
            bid_ntce_ord='000',
            contract_no='NOTICE',
            contract_ord='',
            win_method='적격심사',
        )
        result_item = {
            'bidNtceNo': 'R26BK00000500',
            'bidNtceOrd': '000',
            'bidwinnrNm': '낙찰건설',
            'bidwinnrBizno': '9876543210',
            'sucsfbidRate': '90.0000',
            'sucsfbidAmt': '450000000',
        }
        official_notice = {
            'bidNtceNo': 'R26BK00000500',
            'bidNtceOrd': '000',
            'presmptPrce': '999999999',
            'sucsfbidLwltRate': '89.745',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[official_notice],
        ) as mock_notice_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())

        result = BidResult.objects.get(
            bid_ntce_no='R26BK00000500',
            bid_ntce_ord='000',
        )
        mock_notice_fetch.assert_called_once()
        self.assertEqual(
            mock_notice_fetch.call_args.args,
            ('R26BK00000500', '000'),
        )
        # DB에 이미 있던 정상 가격은 API 값으로 바뀌지 않고, 빈 하한율만 채운다.
        self.assertEqual(result.presume_price, 500_000_000)
        self.assertEqual(result.success_lowest_rate, Decimal('89.745'))

    def test_non_eligible_missing_floor_does_not_repeat_enrichment(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000502',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            success_lowest_rate=None,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000502',
            bid_ntce_ord='000',
            contract_no='NOTICE',
            contract_ord='',
            win_method='수의시담-수의시담',
        )
        result_item = {
            'bidNtceNo': 'R26BK00000502',
            'bidNtceOrd': '000',
            'bidwinnrNm': '수의건설',
            'bidwinnrBizno': '9876543212',
            'sucsfbidRate': '100.0000',
            'sucsfbidAmt': '500000000',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
        ) as exact_fetch:
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())

        exact_fetch.assert_not_called()
        result = BidResult.objects.get(
            bid_ntce_no='R26BK00000502',
            bid_ntce_ord='000',
        )
        self.assertIsNone(result.success_lowest_rate)

    def test_eligible_official_blank_floor_is_cached_and_exact_checked_once(self):
        announcement = BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000503',
            bid_ntce_ord='000',
            presume_price=500_000_000,
            success_lowest_rate=None,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000503',
            bid_ntce_ord='000',
            contract_no='NOTICE',
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
        )
        result_item = {
            'bidNtceNo': 'R26BK00000503',
            'bidNtceOrd': '000',
            'bidwinnrNm': '빈값건설',
            'bidwinnrBizno': '9876543213',
            'sucsfbidRate': '90.0000',
            'sucsfbidAmt': '450000000',
        }
        blank_official_notice = {
            'bidNtceNo': 'R26BK00000503',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidLwltRate': '',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[blank_official_notice],
        ) as exact_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())

        exact_fetch.assert_called_once()
        self.assertEqual(
            exact_fetch.call_args.args,
            ('R26BK00000503', '000'),
        )
        announcement.refresh_from_db()
        self.assertIsNotNone(announcement.winning_enrichment_checked_at)
        self.assertIsNone(announcement.success_lowest_rate)

    def test_old_notice_is_supplemented_by_exact_number_lookup(self):
        result_item = {
            'bidNtceNo': 'R26BK00000501',
            'bidNtceOrd': '000',
            'bidwinnrNm': '남산건설',
            'bidwinnrBizno': '9876543211',
            'sucsfbidRate': '90.0000',
            'sucsfbidAmt': '450000000',
        }
        exact_notice = {
            'bidNtceNo': 'R26BK00000501',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidLwltRate': '89.745',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[exact_notice],
        ) as exact_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ) as sleep_mock:
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())

        exact_fetch.assert_called_once()
        self.assertEqual(
            exact_fetch.call_args.args,
            ('R26BK00000501', '000'),
        )
        sleep_mock.assert_called_once()
        result = BidResult.objects.get(
            bid_ntce_no='R26BK00000501',
            bid_ntce_ord='000',
        )
        self.assertEqual(result.presume_price, 500_000_000)
        self.assertEqual(result.success_lowest_rate, Decimal('89.745'))

    def test_result_is_saved_before_enrichment_rate_limit(self):
        result_item = {
            'bidNtceNo': 'R26BK00000510',
            'bidNtceOrd': '000',
            'bidwinnrNm': '선저장건설',
            'bidwinnrBizno': '9876543299',
            'sucsfbidRate': '90.0000',
            'sucsfbidAmt': '450000000',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            side_effect=ApiRateLimitError('호출 한도 초과'),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())

        self.assertTrue(
            BidResult.objects.filter(
                bid_ntce_no='R26BK00000510',
                bid_ntce_ord='000',
                company_bizno='9876543299',
            ).exists()
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_first_exact_enrichment_survives_later_key_rate_limit(self):
        result_items = [
            {
                'bidNtceNo': 'R26BK00000520',
                'bidNtceOrd': '000',
                'bidwinnrNm': 'A건설',
                'bidwinnrBizno': '9876543520',
                'sucsfbidAmt': '450000000',
            },
            {
                'bidNtceNo': 'R26BK00000521',
                'bidNtceOrd': '000',
                'bidwinnrNm': 'B건설',
                'bidwinnrBizno': '9876543521',
                'sucsfbidAmt': '460000000',
            },
        ]
        first_notice = {
            'bidNtceNo': 'R26BK00000520',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidLwltRate': '89.745',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업(0002)',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=result_items,
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            side_effect=[
                [first_notice],
                ApiRateLimitError('호출 한도 초과'),
            ],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            checkpoint_files = list(
                Path(temp_dir).rglob('checkpoint_R26BK00000520_000.json')
            )
            checkpoint = json.loads(
                checkpoint_files[0].read_text(encoding='utf-8')
            )

        license_fetch.assert_not_called()
        self.assertEqual(len(checkpoint_files), 1)
        self.assertEqual(checkpoint['noticeItems'], [first_notice])
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000520',
            bid_ntce_ord='000',
        )
        self.assertEqual(announcement.presume_price, 500_000_000)
        self.assertEqual(
            announcement.success_lowest_rate,
            Decimal('89.745'),
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertIsNotNone(announcement.winning_enrichment_checked_at)
        first_result = BidResult.objects.get(
            bid_ntce_no='R26BK00000520',
            company_bizno='9876543520',
        )
        self.assertEqual(first_result.presume_price, 500_000_000)
        self.assertEqual(first_result.success_lowest_rate, Decimal('89.745'))
        self.assertTrue(
            BidResult.objects.filter(
                bid_ntce_no='R26BK00000521',
                company_bizno='9876543521',
            ).exists()
        )

    def test_empty_exact_response_creates_stub_and_respects_cooldown(self):
        result_item = {
            'bidNtceNo': 'R26BK00000522',
            'bidNtceOrd': '000',
            'bidwinnrNm': '빈값건설',
            'bidwinnrBizno': '9876543522',
            'sucsfbidAmt': '450000000',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[],
        ) as exact_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            checkpoint_files = list(
                Path(temp_dir).rglob('checkpoint_R26BK00000522_000.json')
            )

        exact_fetch.assert_called_once()
        self.assertEqual(len(checkpoint_files), 1)
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000522',
            bid_ntce_ord='000',
        )
        self.assertEqual(announcement.bid_ntce_nm, '')
        self.assertIsNotNone(announcement.winning_enrichment_checked_at)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_blank_general_license_is_confirmed_by_license_api(self):
        result_item = {
            'bidNtceNo': 'R26BK00000523',
            'bidNtceOrd': '000',
            'bidwinnrNm': '면허건설',
            'bidwinnrBizno': '9876543523',
            'sucsfbidAmt': '450000000',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000523',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000523',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '',
            'permsnIndstrytyList': '건축공사업/0002',
            'indstrytyMfrcFldList': '',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            return_value=[license_item],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            checkpoint_files = list(
                Path(temp_dir).rglob('checkpoint_R26BK00000523_000.json')
            )
            checkpoint = json.loads(
                checkpoint_files[0].read_text(encoding='utf-8')
            )

        license_fetch.assert_called_once_with('R26BK00000523', '000')
        self.assertEqual(checkpoint['licenseLimitItems'], [license_item])
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000523',
            bid_ntce_ord='000',
        )
        self.assertTrue(announcement.service_scope_confirmed)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_license_rate_limit_resumes_without_result_or_general_refetch(self):
        result_item = {
            'bidNtceNo': 'R26BK00000524',
            'bidNtceOrd': '000',
            'bidwinnrNm': '재개건설',
            'bidwinnrBizno': '9876543524',
            'sucsfbidAmt': '450000000',
        }
        notice_item = {
            'bidNtceNo': 'R26BK00000524',
            'bidNtceOrd': '000',
            'bidNtceNm': '재개 테스트',
            'presmptPrce': '500000000',
            'sucsfbidLwltRate': '89.745',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '실내건축공사업/4990',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000524',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '실내건축공사업/4990',
            'permsnIndstrytyList': '건축공사업/0002',
        }
        BidContract.objects.create(
            bid_ntce_no='R26BK00000524',
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            license_limit_list='',
        )

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            side_effect=[[result_item], []],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[notice_item],
        ) as notice_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            side_effect=[
                ApiRateLimitError('호출 한도 초과'),
                [license_item],
            ],
        ) as license_fetch, patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            with self.assertRaises(ApiRateLimitError):
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            partial_announcement = BidAnnouncement.objects.get(
                bid_ntce_no='R26BK00000524',
                bid_ntce_ord='000',
            )
            self.assertEqual(
                partial_announcement.presume_price,
                500_000_000,
            )
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / 'checkpoint_R26BK00000524_000.json'
            )
            self.assertEqual(
                json.loads(
                    checkpoint_path.read_text(encoding='utf-8')
                )['licenseLookupStatus'],
                'pending',
            )

            # 다음 실행에 낙찰 window가 비어도 checkpoint로
            # 일반 공고를 다시 조회하지 않고 면허만 재개한다.
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            checkpoint = json.loads(
                checkpoint_path.read_text(encoding='utf-8')
            )

        notice_fetch.assert_called_once_with('R26BK00000524', '000')
        self.assertEqual(license_fetch.call_count, 2)
        self.assertEqual(checkpoint['licenseLookupStatus'], 'matched')
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000524',
            bid_ntce_ord='000',
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertIn('건축공사업/0002', announcement.license_limit_list)
        contract = BidContract.objects.get(
            bid_ntce_no='R26BK00000524',
            contract_no=PLACEHOLDER_CONTRACT_NO,
        )
        self.assertIn('건축공사업/0002', contract.license_limit_list)

    def test_dry_run_does_not_consume_pending_license_checkpoint(self):
        checkpoint = {
            'bidNtceNo': 'R26BK00000525',
            'bidNtceOrd': '000',
            'checkedAt': '2026-08-20T10:00:00+09:00',
            'noticeItems': [],
            'licenseLookupStatus': 'pending',
        }

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / 'checkpoint_R26BK00000525_000.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(checkpoint, ensure_ascii=False),
                encoding='utf-8',
            )
            before = checkpoint_path.read_bytes()
            with patch(
                'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            ) as exact_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            ) as license_fetch:
                call_command(
                    'fetch_winning_bids',
                    '--days=1',
                    '--dry-run',
                    stdout=StringIO(),
                )
            after = checkpoint_path.read_bytes()

        self.assertEqual(after, before)
        exact_fetch.assert_not_called()
        license_fetch.assert_not_called()

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_pending_persist_replays_without_another_license_call(self):
        notice_item = {
            'bidNtceNo': 'R26BK00000526',
            'bidNtceOrd': '000',
            'bidNtceNm': '중간 저장 재생',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '토목공사업/0001',
        }
        license_item = {
            'bidNtceNo': 'R26BK00000526',
            'bidNtceOrd': '000',
            'bsnsDivNm': '공사',
            'lcnsLmtNm': '',
            'permsnIndstrytyList': '건축공사업/0002',
        }
        checkpoint = {
            'bidNtceNo': 'R26BK00000526',
            'bidNtceOrd': '000',
            'checkedAt': '2026-08-20T10:00:00+09:00',
            'noticeItems': [notice_item],
            'licenseLimitItems': [license_item],
            'licenseLookupStatus': 'pending_persist',
        }
        BidContract.objects.create(
            bid_ntce_no='R26BK00000526',
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
            license_limit_list='토목공사업/0001',
        )

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / 'checkpoint_R26BK00000526_000.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(checkpoint, ensure_ascii=False),
                encoding='utf-8',
            )
            with patch(
                'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            ) as exact_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
            ) as license_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.time.sleep',
            ):
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
            saved_checkpoint = json.loads(
                checkpoint_path.read_text(encoding='utf-8')
            )

        exact_fetch.assert_not_called()
        license_fetch.assert_not_called()
        self.assertEqual(saved_checkpoint['licenseLookupStatus'], 'matched')
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000526',
            bid_ntce_ord='000',
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertIn('건축공사업/0002', announcement.license_limit_list)
        contract = BidContract.objects.get(
            bid_ntce_no='R26BK00000526',
            contract_no=PLACEHOLDER_CONTRACT_NO,
        )
        self.assertIn('건축공사업/0002', contract.license_limit_list)
        self.assertNotIn('토목공사업/0001', contract.license_limit_list)

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_unknown_license_response_waits_until_retry_after(self):
        notice_item = {
            'bidNtceNo': 'R26BK00000527',
            'bidNtceOrd': '000',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        checkpoint = {
            'bidNtceNo': 'R26BK00000527',
            'bidNtceOrd': '000',
            'checkedAt': '2026-08-20T10:00:00+09:00',
            'noticeItems': [notice_item],
            'licenseLimitItems': [],
            'licenseLookupStatus': 'pending',
            'retryAfter': '2099-01-01T00:00:00+09:00',
        }

        with TemporaryDirectory() as temp_dir:
            checkpoint_path = (
                Path(temp_dir)
                / 'enrichment_checkpoints'
                / 'checkpoint_R26BK00000527_000.json'
            )
            checkpoint_path.parent.mkdir(parents=True)
            checkpoint_path.write_text(
                json.dumps(checkpoint, ensure_ascii=False),
                encoding='utf-8',
            )
            with patch(
                'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
                Path(temp_dir),
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
                return_value=[],
            ), patch(
                'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            ) as exact_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.fetch_notice_license_limits',
                return_value=[],
            ) as license_fetch, patch(
                'g2b.management.commands.fetch_winning_bids.time.sleep',
            ):
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
                license_fetch.assert_not_called()

                checkpoint['retryAfter'] = '2000-01-01T00:00:00+09:00'
                checkpoint_path.write_text(
                    json.dumps(checkpoint, ensure_ascii=False),
                    encoding='utf-8',
                )
                call_command('fetch_winning_bids', '--days=1', stdout=StringIO())
                saved_checkpoint = json.loads(
                    checkpoint_path.read_text(encoding='utf-8')
                )

        exact_fetch.assert_not_called()
        license_fetch.assert_called_once_with('R26BK00000527', '000')
        self.assertEqual(saved_checkpoint['licenseLookupStatus'], 'pending')
        self.assertNotEqual(
            saved_checkpoint['retryAfter'],
            '2000-01-01T00:00:00+09:00',
        )

    def test_empty_exact_response_preserves_existing_result_official_values(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000511',
            bid_ntce_ord='000',
            presume_price=None,
            success_lowest_rate=None,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000511',
            bid_ntce_ord='000',
            contract_no=PLACEHOLDER_CONTRACT_NO,
            contract_ord='',
            procurement_type='공사',
            win_method='적격심사',
        )
        BidResult.objects.create(
            bid_ntce_no='R26BK00000511',
            bid_ntce_ord='000',
            company_bizno='9876543288',
            bid_class_no='',
            bid_progress_ord='',
            presume_price=700_000_000,
            success_lowest_rate=Decimal('88.745'),
        )
        result_item = {
            'bidNtceNo': 'R26BK00000511',
            'bidNtceOrd': '000',
            'bidwinnrNm': '보존건설',
            'bidwinnrBizno': '9876543288',
            'sucsfbidAmt': '650000000',
        }

        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[result_item],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_notices_by_no',
            return_value=[],
        ), patch(
            'g2b.management.commands.fetch_winning_bids.time.sleep',
        ):
            call_command('fetch_winning_bids', '--days=1', stdout=StringIO())

        result = BidResult.objects.get(
            bid_ntce_no='R26BK00000511',
            bid_ntce_ord='000',
            company_bizno='9876543288',
        )
        self.assertEqual(result.presume_price, 700_000_000)
        self.assertEqual(result.success_lowest_rate, Decimal('88.745'))
        self.assertEqual(result.bid_amt, 650_000_000)

    def test_no_server_filter_debug_mode_accepts_none_filters(self):
        with TemporaryDirectory() as temp_dir, patch(
            'g2b.management.commands.fetch_winning_bids.RAW_WINNING_BIDS_DIR',
            Path(temp_dir),
        ), patch(
            'g2b.management.commands.fetch_winning_bids.fetch_construction_successful_bids',
            return_value=[],
        ) as result_fetch:
            call_command(
                'fetch_winning_bids',
                '--days=1',
                '--no-server-filter',
                stdout=StringIO(),
            )

        self.assertIsNone(result_fetch.call_args.kwargs['server_filters'])


class RepairCollectedRawCommandTests(TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.raw_root = Path(self.temp_dir.name)

    def write_json(self, relative_path: str, payload) -> Path:
        path = self.raw_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding='utf-8',
        )
        return path

    @staticmethod
    def notice_item(name: str) -> dict:
        return {
            'bidNtceNo': 'R26BK00000600',
            'bidNtceOrd': '000',
            'bidNtceNm': name,
            'bidNtceDt': '2026-08-01 10:00',
            'opengDt': '2026-08-02 10:00',
            'presmptPrce': '500000000',
            'bidMethdNm': '전자입찰',
            'sucsfbidMthdNm': '적격심사',
            'sucsfbidLwltRate': '89.745',
            'cntrctCnclsMthdNm': '제한경쟁',
            'bidNtceDtlUrl': 'https://example.test/notice/600',
        }

    def contract_item(self, contract_ord: str, amount: int) -> dict:
        return {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000600',
            'bidNtceOrd': '000',
            'bidNtceNm': '실계약 원본',
            'cntrctNo': 'R26TA00000600',
            'cntrctOrd': contract_ord,
            'cntrctAmt': str(amount),
        }

    @staticmethod
    def result_item() -> dict:
        return {
            'bidNtceNo': 'R26BK00000600',
            'bidNtceOrd': '000',
            'bidwinnrNm': '복구건설',
            'bidwinnrBizno': '1112233333',
            'bidClsfcNo': '0',
            'rbidNo': '0',
            'sucsfbidRate': '90.1234',
            'sucsfbidAmt': '480000000',
        }

    def test_replays_all_raw_types_in_order_and_is_idempotent(self):
        old_notice = self.notice_item('예전 공고명')
        new_notice = {
            'bidNtceNo': 'R26BK00000600',
            'bidNtceOrd': '000',
            'bidNtceNm': '최신 공고명',
            'bidNtceDtlUrl': 'https://example.test/notice/600/latest',
        }
        self.write_json(
            'notices/notices_20260801_20260801.json',
            [old_notice, '잘못된 행'],
        )
        self.write_json(
            'notices/notices_20260802_20260802.json',
            [new_notice],
        )
        self.write_json(
            'contracts/contracts_20260803_20260803.json',
            [
                self.contract_item('01', 480_000_000),
                self.contract_item('02', 490_000_000),
                {'bsnsDivNm': '물품', 'bidNtceNo': 'SKIP'},
            ],
        )
        self.write_json(
            'winning_bids/winning_bids_20260804_20260804.json',
            [self.result_item()],
        )
        checked_at = timezone.now() - timedelta(hours=2)
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
            a_value_status='confirmed',
            base_amount_status='checked_missing',
            a_value_checked_at=checked_at,
            base_amount_checked_at=checked_at,
        )
        # 0008 직후 기존 실계약은 계약차수를 알 수 없어 빈 문자열이다.
        BidContract.objects.create(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
            contract_no='R26TA00000600',
            contract_ord='',
            contract_amt=490_000_000,
        )
        output = StringIO()

        with patch(
            'g2b.services.g2b_construction_client.request_json',
        ) as mock_request:
            call_command(
                'repair_collected_raw',
                '--raw-root',
                str(self.raw_root),
                '--batch-size=1',
                stdout=output,
            )
        mock_request.assert_not_called()

        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
        )
        self.assertEqual(announcement.bid_ntce_nm, '최신 공고명')
        self.assertEqual(
            announcement.bid_ntce_url,
            'https://example.test/notice/600/latest',
        )
        self.assertEqual(announcement.a_value_status, 'confirmed')
        self.assertEqual(announcement.base_amount_status, 'checked_missing')
        self.assertEqual(announcement.a_value_checked_at, checked_at)
        self.assertEqual(announcement.base_amount_checked_at, checked_at)

        real_contracts = BidContract.objects.filter(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
            contract_no='R26TA00000600',
        ).order_by('contract_ord')
        self.assertEqual(
            list(real_contracts.values_list('contract_ord', 'contract_amt')),
            [('01', 480_000_000), ('02', 490_000_000)],
        )
        self.assertFalse(real_contracts.filter(contract_ord='').exists())
        for contract in real_contracts:
            self.assertEqual(contract.ntce_date, '20260801')
            self.assertEqual(contract.presume_price, 500_000_000)
            self.assertEqual(contract.procurement_method, '제한경쟁')
            self.assertEqual(contract.bid_method, '전자입찰')
            self.assertEqual(contract.win_method, '적격심사')

        result = BidResult.objects.get(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
        )
        self.assertEqual(result.presume_price, 500_000_000)
        self.assertEqual(result.success_lowest_rate, Decimal('89.745'))
        self.assertIn('notices: 파일 2 / JSON 3', output.getvalue())
        self.assertIn('contracts: 파일 1 / JSON 3', output.getvalue())
        self.assertIn('results: 파일 1 / JSON 1', output.getvalue())

        # 중간 실패처럼 목표차수와 legacy 빈차수가 같이 남아도 다음 실행에서
        # raw 목표차수를 정본으로 두고 빈차수 중복을 정리한다.
        BidContract.objects.create(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
            contract_no='R26TA00000600',
            contract_ord='',
            contract_amt=490_000_000,
        )
        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            '--batch-size=2',
            stdout=StringIO(),
        )
        self.assertEqual(BidAnnouncement.objects.count(), 1)
        self.assertEqual(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000600',
                bid_ntce_ord='000',
            ).count(),
            3,
        )
        self.assertEqual(BidResult.objects.count(), 1)
        self.assertFalse(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000600',
                bid_ntce_ord='000',
                contract_no='R26TA00000600',
                contract_ord='',
            ).exists()
        )

    def test_repair_keeps_normal_pipeline_scope(self):
        ineligible_notice = {
            'bidNtceNo': 'R26BK00000602',
            'bidNtceOrd': '000',
            'bidNtceNm': '적격심사 범위 밖 공고',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '최저가낙찰제',
        }
        out_of_scope_contract = {
            'bsnsDivNm': '공사',
            'bidNtceNo': 'R26BK00000602',
            'bidNtceOrd': '000',
            'cntrctNo': 'R26TA00000602',
            'cntrctOrd': '00',
        }
        self.write_json(
            'notices/notices_20260801_20260801.json',
            [ineligible_notice],
        )
        self.write_json(
            'contracts/contracts_20260802_20260802.json',
            [out_of_scope_contract],
        )

        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            stdout=StringIO(),
        )

        self.assertFalse(
            BidAnnouncement.objects.filter(
                bid_ntce_no='R26BK00000602',
            ).exists()
        )
        self.assertFalse(
            BidContract.objects.filter(
                bid_ntce_no='R26BK00000602',
            ).exists()
        )

    def test_empty_replay_context_does_not_erase_existing_values(self):
        BidAnnouncement.objects.create(
            bid_ntce_no='R26BK00000603',
            bid_ntce_ord='000',
            presume_price=None,
            success_lowest_rate=None,
        )
        BidContract.objects.create(
            bid_ntce_no='R26BK00000603',
            bid_ntce_ord='000',
            contract_no='R26TA00000603',
            contract_ord='01',
            ntce_date='20260701',
            presume_price=800_000_000,
            procurement_method='기존계약방식',
            bid_method='기존입찰방식',
            win_method='기존낙찰방식',
            std_contract_method='기존표준방식',
            contract_amt=700_000_000,
        )
        BidResult.objects.create(
            bid_ntce_no='R26BK00000603',
            bid_ntce_ord='000',
            company_bizno='3334455555',
            bid_class_no='0',
            bid_progress_ord='0',
            presume_price=800_000_000,
            success_lowest_rate=Decimal('87.745'),
            bid_amt=700_000_000,
        )
        self.write_json(
            'contracts/contracts_20260801_20260801.json',
            [
                {
                    'bsnsDivNm': '공사',
                    'bidNtceNo': 'R26BK00000603',
                    'bidNtceOrd': '000',
                    'cntrctNo': 'R26TA00000603',
                    'cntrctOrd': '01',
                    'cntrctAmt': '710000000',
                }
            ],
        )
        self.write_json(
            'winning_bids/winning_bids_20260801_20260801.json',
            [
                {
                    'bidNtceNo': 'R26BK00000603',
                    'bidNtceOrd': '000',
                    'bidwinnrBizno': '3334455555',
                    'bidClsfcNo': '0',
                    'rbidNo': '0',
                    'sucsfbidAmt': '710000000',
                }
            ],
        )

        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            '--types=contracts,results',
            stdout=StringIO(),
        )

        contract = BidContract.objects.get(
            bid_ntce_no='R26BK00000603',
            bid_ntce_ord='000',
            contract_no='R26TA00000603',
            contract_ord='01',
        )
        self.assertEqual(contract.ntce_date, '20260701')
        self.assertEqual(contract.presume_price, 800_000_000)
        self.assertEqual(contract.procurement_method, '기존계약방식')
        self.assertEqual(contract.bid_method, '기존입찰방식')
        self.assertEqual(contract.win_method, '기존낙찰방식')
        self.assertEqual(contract.std_contract_method, '기존표준방식')
        self.assertEqual(contract.contract_amt, 710_000_000)

        result = BidResult.objects.get(
            bid_ntce_no='R26BK00000603',
            bid_ntce_ord='000',
        )
        self.assertEqual(result.presume_price, 800_000_000)
        self.assertEqual(result.success_lowest_rate, Decimal('87.745'))
        self.assertEqual(result.bid_amt, 710_000_000)

    def test_enrichment_file_is_context_only_for_results(self):
        enrichment = {
            'bidNtceNo': 'R26BK00000601',
            'bidNtceOrd': '000',
            'presmptPrce': '700000000',
            'sucsfbidLwltRate': '88.745',
        }
        result_item = {
            'bidNtceNo': 'R26BK00000601',
            'bidNtceOrd': '000',
            'bidwinnrNm': '문맥건설',
            'bidwinnrBizno': '2223344444',
            'sucsfbidRate': '89.0000',
        }
        self.write_json(
            'winning_bids/notices_enrichment_20260801_20260801.json',
            [enrichment],
        )
        self.write_json(
            'winning_bids/winning_bids_20260801_20260801.json',
            [result_item],
        )

        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            '--types=results',
            stdout=StringIO(),
        )

        self.assertEqual(BidAnnouncement.objects.count(), 0)
        self.assertEqual(BidContract.objects.count(), 0)
        result = BidResult.objects.get(bid_ntce_no='R26BK00000601')
        self.assertEqual(result.presume_price, 700_000_000)
        self.assertEqual(result.success_lowest_rate, Decimal('88.745'))

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_terminal_checkpoint_can_replay_notice_and_license_evidence(self):
        item = self.notice_item('면허 checkpoint 복구')
        item['mainCnsttyNm'] = '건축공사업/0002'
        self.write_json(
            'winning_bids/enrichment_checkpoints/'
            'checkpoint_R26BK00000600_000.json',
            {
                'bidNtceNo': 'R26BK00000600',
                'bidNtceOrd': '000',
                'licenseLookupStatus': 'matched',
                'noticeItems': [item],
                'licenseLimitItems': [
                    {
                        'bidNtceNo': 'R26BK00000600',
                        'bidNtceOrd': '000',
                        'bsnsDivNm': '공사',
                        'permsnIndstrytyList': '건축공사업/0002',
                    }
                ],
                'items': [item],
            },
        )
        actual_contract = BidContract.objects.create(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
            contract_no='R26TA00000600',
            contract_ord='00',
            license_limit_list='실내건축공사업/4990',
        )

        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            '--types=notices',
            stdout=StringIO(),
        )

        announcement = BidAnnouncement.objects.get(
            bid_ntce_no='R26BK00000600',
            bid_ntce_ord='000',
        )
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertIn('건축공사업/0002', announcement.license_limit_list)
        placeholder = BidContract.objects.get(
            bid_ntce_no='R26BK00000600',
            contract_no=PLACEHOLDER_CONTRACT_NO,
        )
        self.assertIn('건축공사업/0002', placeholder.license_limit_list)
        actual_contract.refresh_from_db()
        self.assertEqual(
            actual_contract.license_limit_list,
            '건축공사업/0002',
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_pending_persist_contract_checkpoint_repairs_official_evidence(self):
        key = ('R26BK00000610', '000')
        notice_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bidNtceNm': '중간 checkpoint 복구',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '',
        }
        self.write_json(
            'contracts/notice_backfill_checkpoints/'
            'checkpoint_R26BK00000610_000.json',
            {
                'bidNtceNo': key[0],
                'bidNtceOrd': key[1],
                'licenseLookupStatus': 'pending_persist',
                'noticeItems': [notice_item],
                'licenseLimitItems': [{
                    'bidNtceNo': key[0],
                    'bidNtceOrd': key[1],
                    'bsnsDivNm': '공사',
                    'permsnIndstrytyList': '건축공사업/0002',
                }],
                'items': [],
            },
        )
        actual_contract = BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no='R26TA00000610',
            contract_ord='00',
            license_limit_list='실내건축공사업/4990',
        )

        with patch(
            'g2b.services.g2b_construction_client.request_json',
        ) as mock_request:
            call_command(
                'repair_collected_raw',
                '--raw-root',
                str(self.raw_root),
                '--types=notices',
                stdout=StringIO(),
            )

        mock_request.assert_not_called()
        announcement = BidAnnouncement.objects.get(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
        )
        actual_contract.refresh_from_db()
        self.assertTrue(announcement.service_scope_confirmed)
        self.assertEqual(
            announcement.license_limit_list,
            '건축공사업/0002',
        )
        self.assertEqual(
            actual_contract.license_limit_list,
            '건축공사업/0002',
        )

    @override_settings(
        G2B_SERVER_FILTERS={
            'notice': {
                'indstrytyNm': '건축공사업',
                'intrntnlDivCd': '',
            }
        }
    )
    def test_repair_applies_official_rejection_to_stale_contracts(self):
        key = ('R26BK00000611', '000')
        notice_item = {
            'bidNtceNo': key[0],
            'bidNtceOrd': key[1],
            'bidNtceNm': '비대상 checkpoint 복구',
            'presmptPrce': '500000000',
            'sucsfbidMthdNm': '적격심사',
            'mainCnsttyNm': '건축공사업/0002',
        }
        self.write_json(
            'notices/notices_20260820_20260820.json',
            [notice_item],
        )
        self.write_json(
            'winning_bids/enrichment_checkpoints/'
            'checkpoint_R26BK00000611_000.json',
            {
                'bidNtceNo': key[0],
                'bidNtceOrd': key[1],
                # 8/30에 terminal을 재사용했지만 실제 면허 조회는 8/20.
                'checkedAt': '2026-08-30T10:00:00+09:00',
                'licenseCheckedAt': '2026-08-20T10:00:00+09:00',
                'licenseLookupStatus': 'matched',
                'noticeItems': [notice_item],
                'licenseLimitItems': [{
                    'bidNtceNo': key[0],
                    'bidNtceOrd': key[1],
                    'bsnsDivNm': '공사',
                    'lcnsLmtNm': '건축공사업/0002',
                }],
                'items': [notice_item],
            },
        )
        self.write_json(
            'contracts/notice_backfill_checkpoints/'
            'checkpoint_R26BK00000611_000.json',
            {
                'bidNtceNo': key[0],
                'bidNtceOrd': key[1],
                'checkedAt': '2026-08-21T10:00:00+09:00',
                'licenseCheckedAt': '2026-08-21T10:00:00+09:00',
                'licenseLookupStatus': 'pending_persist',
                'noticeItems': [notice_item],
                'licenseLimitItems': [{
                    'bidNtceNo': key[0],
                    'bidNtceOrd': key[1],
                    'bsnsDivNm': '공사',
                    'lcnsLmtNm': '실내건축공사업/4990',
                }],
                'items': [{
                    **notice_item,
                    'mainCnsttyNm': '실내건축공사업/4990',
                }],
            },
        )
        actual_contract = BidContract.objects.create(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
            contract_no='R26TA00000611',
            contract_ord='00',
            procurement_type='공사',
            win_method='적격심사',
            presume_price=500_000_000,
            license_limit_list='건축공사업/0002',
        )

        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            '--types=notices',
            stdout=StringIO(),
        )

        announcement = BidAnnouncement.objects.get(
            bid_ntce_no=key[0],
            bid_ntce_ord=key[1],
        )
        actual_contract.refresh_from_db()
        self.assertFalse(announcement.service_scope_confirmed)
        self.assertEqual(
            actual_contract.license_limit_list,
            '실내건축공사업/4990',
        )
        from g2b.ui_api import _eligible_contract_queryset
        self.assertFalse(
            _eligible_contract_queryset().filter(
                pk=actual_contract.pk,
            ).exists()
        )

    def test_dry_run_and_type_filter_do_not_write(self):
        self.write_json(
            'notices/notices_20260801_20260801.json',
            [self.notice_item('dry-run 공고')],
        )
        self.write_json(
            'contracts/contracts_20260801_20260801.json',
            [self.contract_item('00', 1)],
        )
        self.write_json(
            'winning_bids/winning_bids_20260801_20260801.json',
            [self.result_item()],
        )
        output = StringIO()

        call_command(
            'repair_collected_raw',
            '--raw-root',
            str(self.raw_root),
            '--types=notices/contracts',
            '--dry-run',
            stdout=output,
        )

        self.assertEqual(BidAnnouncement.objects.count(), 0)
        self.assertEqual(BidContract.objects.count(), 0)
        self.assertEqual(BidResult.objects.count(), 0)
        self.assertIn('DB 쓰기 0 (dry-run)', output.getvalue())
        self.assertNotIn('  results:', output.getvalue())

    def test_preflight_parse_error_writes_nothing(self):
        self.write_json(
            'notices/notices_20260801_20260801.json',
            [self.notice_item('정상 공고')],
        )
        broken_path = self.raw_root / 'contracts/contracts_20260802_20260802.json'
        broken_path.parent.mkdir(parents=True, exist_ok=True)
        broken_path.write_text('{broken-json', encoding='utf-8')

        with self.assertRaises(CommandError):
            call_command(
                'repair_collected_raw',
                '--raw-root',
                str(self.raw_root),
                stdout=StringIO(),
            )

        self.assertEqual(BidAnnouncement.objects.count(), 0)
        self.assertEqual(BidContract.objects.count(), 0)
        self.assertEqual(BidResult.objects.count(), 0)
